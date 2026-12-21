"""
Бюджет движения денег из бюджета P&L.

Статья P&L → статьи ДДС с долями по факту оплат базы:
    выручка                 → поступления операционной деятельности (как в базе), с НДС
    себестоимость товаров   → поставщики и ФТС (1201*, 1202*), с НДС
    ФОТ (2401001)           → зарплата 87%, НДФЛ 13% — ЕНП
    взносы (2401002)        → ЕНП
    прочие                  → статьи ДДС из «Привязки статей ДДС к P&L» (оплата → счёт P&L)
НДС к уплате = НДС с выручки − НДС в расходах «с НДС», платится в ЕНП.
Сдвиг оплаты и НДС статьи — «Условия оплат» (CashTerm); без строки — тот же месяц.
Сдвиг за декабрь переносится на январь того же года (как установившийся режим).
Строки вне P&L (налоги сверх, кредиты, вложения) — CashBudgetLine сценария.
"""

from __future__ import annotations

from collections import defaultdict

from django.db.models import Sum

from dashboard.models.cash_balance_model import CashBalance
from dashboard.models.cash_flow_model import CashFlow
from gl.models import GLAccount, Section
from treasury.models.cf_item_model import CFItem

from ..models import BudgetValue, BudgetVersion, CashBudgetCell, CashBudgetLine, CashTerm, CFPLMap, PLMode
from .budget import window_months
from .vat import rate_on

ENP = "120701"
PAYROLL = "120601"
NDFL = 0.13
NON_CASH = ("2501",)          # курсовые разницы
NO_GAP = "—"                  # строка без статьи ДДС


def _base_turnover(v: BudgetVersion) -> dict[str, float]:
    months = window_months(v)
    lo, hi = f"{months[0]:%Y-%m}", f"{months[-1]:%Y-%m}"
    return {c: s or 0.0 for c, s in CashFlow.objects.filter(period__gte=lo, period__lte=hi, is_conversion=False,
                                                                    cf_code__isnull=False)
            .values_list("cf_code").annotate(s=Sum("amount_rub"))}


def _opening(v: BudgetVersion) -> tuple[float, str]:
    if v.cash_opening is not None:
        return float(v.cash_opening), "задан в сценарии"
    last = CashBalance.objects.order_by("-date").values_list("date", flat=True).first()
    if not last:
        return 0.0, "нет остатков"
    s = CashBalance.objects.filter(date=last).aggregate(s=Sum("eb_rub"))["s"] or 0.0
    return float(s), f"фактический остаток на {last:%d.%m.%Y}"


class CashMap:
    def __init__(self, v: BudgetVersion):
        self.turn = _base_turnover(v)
        self.items = {c.code: c for c in CFItem.objects.select_related("parent")}
        self.terms = {t.account.code: t for t in CashTerm.objects.select_related("account")}
        self.parent = dict(GLAccount.objects.filter(parent__isnull=False).values_list("code", "parent__code"))
        self.by_acc: dict[str, list[tuple[str, bool]]] = defaultdict(list)
        for m in CFPLMap.objects.filter(mode=PLMode.PL, account__isnull=False).select_related("cf_item", "account"):
            self.by_acc[m.account.code].append((m.cf_item.code, m.with_vat))

    def term(self, code: str):
        t = self.terms.get(code) or self.terms.get(self.parent.get(code, ""))
        return t

    def _shares(self, codes: list[str]) -> list[tuple[str, float]]:
        w = [(c, abs(self.turn.get(c, 0.0))) for c in codes]
        tot = sum(x for _, x in w)
        if not tot:
            return [(codes[0], 1.0)] if codes else []
        return [(c, x / tot) for c, x in w if x]

    def targets(self, code: str, section: int) -> tuple[list[tuple[str, float]], bool, str]:
        """→ [(статья ДДС, доля)], с НДС, как определено."""
        if section == Section.REVENUE:
            ins = [c for c, s in self.turn.items() if c.startswith("1101") and s > 0] or ["110101"]
            return self._shares(ins), True, "поступления от продаж по долям базы"
        if code.startswith("2201"):
            outs = [c for c in self.turn if c[:4] in ("1201", "1202")] or ["120101"]
            return self._shares(outs), True, "поставщики и ФТС по долям оплат базы"
        if code == "2401001":
            return [(PAYROLL, 1 - NDFL), (ENP, NDFL)], False, "зарплата на руки 87%, НДФЛ 13% в ЕНП"
        if code == "2401002":
            return [(ENP, 1.0)], False, "страховые взносы в ЕНП"
        maps = self.by_acc.get(code) or self.by_acc.get(self.parent.get(code, ""), [])
        if not maps:
            return [], True, "нет статьи ДДС с оплатой на этот счёт"
        vat = any(w for _, w in maps)
        return self._shares([c for c, _ in maps]), vat, "по привязке статей ДДС"


def cash_budget(v: BudgetVersion) -> dict:
    cm = CashMap(v)
    plan = defaultdict(lambda: [0.0] * 12)       # cf → 12 мес.
    gaps = defaultdict(lambda: [0.0] * 12)       # счёт P&L без статьи ДДС
    gap_names = {}
    vat_out, vat_in = [0.0] * 12, [0.0] * 12
    explain = []
    rates = [rate_on(__import__("datetime").date(v.year, m, 1)) / 100 for m in range(1, 13)]

    data = defaultdict(lambda: [0.0] * 12)
    names, sections = {}, {}
    for code, name, sec, m, s in (BudgetValue.objects.filter(version=v, source="PLAN")
                                  .values_list("account_code", "account_name", "section", "month")
                                  .annotate(s=Sum("amount"))):
        data[code][m - 1] += s or 0.0
        names[code], sections[code] = name, sec

    for code in sorted(data):
        if code.startswith(NON_CASH) or sections[code] == Section.TAX:
            continue
        vals = data[code]
        targets, vat, how = cm.targets(code, sections[code])
        t = cm.term(code)
        lag = t.lag if t else 0
        if t is not None and sections[code] != Section.REVENUE:
            vat = t.with_vat
        if code.startswith("2401"):
            vat = False
        if code == "2401002" and t is None:
            lag = 1
        gross = [x * (1 + rates[i]) if vat else x for i, x in enumerate(vals)]
        for i, x in enumerate(vals):
            if vat:
                (vat_out if x > 0 else vat_in)[i] += abs(x) * rates[i]
        shifted = [gross[(i - lag) % 12] for i in range(12)]
        if not targets:
            gaps[code] = [a + b for a, b in zip(gaps[code], shifted)]
            gap_names[code] = names[code]
        for cf, share in targets:
            plan[cf] = [a + b * share for a, b in zip(plan[cf], shifted)]
        explain.append({"code": code, "name": names[code], "how": how, "lag": lag, "vat": vat,
                        "cf": ", ".join(f"{cf} {cm.items[cf].name if cf in cm.items else ''} {share * 100:.0f}%"
                                        for cf, share in targets) or "—",
                        "total": sum(vals)})

    vat_due = [vat_out[i] - vat_in[i] for i in range(12)]
    vat_pay = [-max(vat_due[(i - 1) % 12], 0) for i in range(12)]
    plan[ENP] = [a + b for a, b in zip(plan[ENP], vat_pay)]

    extra = list(CashBudgetLine.objects.filter(version=v).select_related("cf_item"))
    for l in extra:
        plan[l.cf_item.code] = [a + float(getattr(l, f"m{i}")) for i, a in enumerate(plan[l.cf_item.code], start=1)]

    # ручные суммы заменяют расчёт
    manual = {}                 # (статья, месяц) → сумма по расчёту
    for c in CashBudgetCell.objects.filter(version=v).select_related("cf_item"):
        manual[(c.cf_item.code, c.month)] = plan[c.cf_item.code][c.month - 1]
        plan[c.cf_item.code][c.month - 1] = float(c.amount)

    opening, opening_src = _opening(v)
    rows = []
    act_names = {1: "Операционная деятельность", 2: "Инвестиционная деятельность", 3: "Финансовая деятельность",
                 4: "Внутригрупповые перемещения"}
    dir_names = {1: "Поступления", 2: "Выплаты"}
    tree = {}          # act → dir → article code → [leaf codes]
    for cf in plan:
        item = cm.items.get(cf)
        act, d = (item.activity, item.direction) if item else (1, 2)
        art = item.parent.code if item and item.parent_id and item.parent else cf
        tree.setdefault(act, {}).setdefault(d, {}).setdefault(art, []).append(cf)

    def summ(codes):
        return [sum(plan[c][i] for c in codes) for i in range(12)]

    def base(codes):
        return sum(cm.turn.get(c, 0.0) for c in codes)

    net = [0.0] * 12
    open_state = {}
    for act in sorted(tree):
        a_codes = [c for d in tree[act].values() for arts in d.values() for c in arts]
        aid = f"a{act}"
        open_state[aid] = True
        tot = summ(a_codes)
        net = [x + y for x, y in zip(net, tot)]
        rows.append({"kind": "activity", "label": act_names.get(act, str(act)), "code": "", "vals": tot,
                     "base": base(a_codes), "id": aid, "parents": [], "children": True})
        for d in sorted(tree[act]):
            d_codes = [c for arts in tree[act][d].values() for c in arts]
            did = f"{aid}d{d}"
            open_state[did] = True
            rows.append({"kind": "direction", "label": dir_names.get(d, str(d)), "code": "", "vals": summ(d_codes),
                         "base": base(d_codes), "id": did, "parents": [aid], "children": True})
            for art in sorted(tree[act][d]):
                leaves = sorted(tree[act][d][art])
                aitem = cm.items.get(art)
                if leaves == [art]:
                    rows.append({"kind": "article", "label": aitem.name if aitem else art, "code": art,
                                 "vals": plan[art], "base": base([art]), "id": "", "parents": [aid, did],
                                 "children": False, "cf": art, "dir": d})
                    continue
                rid = f"{did}r{art}"
                open_state[rid] = True
                rows.append({"kind": "article", "label": aitem.name if aitem else art, "code": art,
                             "vals": summ(leaves), "base": base(leaves), "id": rid, "parents": [aid, did],
                             "children": True})
                for cf in leaves:
                    item = cm.items.get(cf)
                    rows.append({"kind": "sub", "label": item.name if item else cf, "code": cf, "vals": plan[cf],
                                 "base": base([cf]), "id": "", "parents": [aid, did, rid], "children": False,
                                 "cf": cf, "dir": d})
    if gaps:
        tot = [sum(g[i] for g in gaps.values()) for i in range(12)]
        net = [a + b for a, b in zip(net, tot)]
        rows.append({"kind": "gap", "label": "Без статьи ДДС — задайте привязку", "code": "", "vals": tot,
                     "base": 0.0, "id": "gap", "parents": [], "children": True})
        open_state["gap"] = True
        for code, vals in sorted(gaps.items()):
            rows.append({"kind": "gaprow", "label": gap_names[code], "code": code, "vals": vals, "base": 0.0,
                         "id": "", "parents": ["gap"], "children": False})
    balance, cur = [], opening
    for x in net:
        cur += x
        balance.append(cur)
    low = min(range(12), key=lambda i: balance[i])
    return {
        "rows": rows, "net": net, "manual": manual, "open_state": open_state, "balance": balance, "opening": opening, "opening_src": opening_src,
        "vat_out": vat_out, "vat_in": vat_in, "vat_pay": vat_pay, "explain": explain,
        "low": low, "low_value": balance[low], "gaps": len(gaps), "extra": len(extra),
        "inflow": sum(sum(x for x in plan[c] if x > 0) for c in plan),
        "outflow": sum(sum(x for x in plan[c] if x < 0) for c in plan) + sum(sum(g) for g in gaps.values()),
    }
