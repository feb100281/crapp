"""Сетка бюджета для редактора и книги: разделы → группы → счета × 12 месяцев, база и отклонение к базе."""

from __future__ import annotations

from collections import defaultdict

from django.db.models import Sum

from dashboard.admin.common import money

from ..models import BudgetLine, BudgetValue, BudgetVersion, PLLine, PLSource
from .budget import window_months
from .seed import COMMON, COMPANY


def _sections():
    from ..admin.report_admin import MARGINS, SECTIONS, TOTALS

    return SECTIONS, TOTALS, MARGINS


def _pct(v, base):
    if not base or abs(base) < 1:
        return ""
    return f"{v / base * 100:.1f}%".replace(".", ",")


def _delta(plan, base):
    """Изменение по модулю к базе («+10%» у расходов — выросли); хуже — когда план ниже базы со знаком."""
    if not base or abs(base) < 1 or not round(plan):
        return "", False
    d = (abs(plan) - abs(base)) / abs(base) * 100
    return f"{'+' if d >= 0 else '−'}{abs(d):.0f}%", plan < base


def plan_rows(v: BudgetVersion, dept: str = "", alloc: bool = False):
    qs = BudgetValue.objects.filter(version=v)
    if dept:
        qs = qs.filter(department=dept)
    if not alloc:
        qs = qs.exclude(source="ALLOC")
    return list(qs.values("month", "section", "group_code", "group_name", "account_code", "account_name")
                .annotate(s=Sum("amount")).order_by())


def base_totals(v: BudgetVersion, dept: str = "", alloc: bool = False) -> dict[str, float]:
    qs = PLLine.objects.filter(period__in=window_months(v))
    if dept:
        qs = qs.filter(department__in=[COMPANY, COMMON] if dept == COMPANY else [dept])
    if not alloc:
        qs = qs.exclude(source=PLSource.ALLOC)
    out: dict[str, float] = defaultdict(float)
    for sec, grp, acc, s in qs.values_list("section", "group_code", "account_code").annotate(s=Sum("amount")):
        out[f"s{sec}"] += s or 0
        out[f"g{grp}"] += s or 0
        if acc != grp:
            out[f"a{acc}"] += s or 0
    return out


def grid(v: BudgetVersion, dept: str = "", alloc: bool = False, unit: str = "rub") -> dict:
    SECTIONS, TOTALS, MARGINS = _sections()
    data = plan_rows(v, dept, alloc)
    base = base_totals(v, dept, alloc)

    def vec():
        return [0.0] * 12

    by_sec, by_grp, by_acc = defaultdict(vec), defaultdict(vec), defaultdict(vec)
    groups, subs = defaultdict(dict), defaultdict(dict)
    for r in data:
        i, s = r["month"] - 1, r["s"] or 0
        by_sec[r["section"]][i] += s
        by_grp[r["group_code"]][i] += s
        groups[r["section"]][r["group_code"]] = r["group_name"]
        if r["account_code"] != r["group_code"]:
            by_acc[r["account_code"]][i] += s
            subs[r["group_code"]][r["account_code"]] = r["account_name"]

    # правила и ручные ячейки (по подразделению — свои; по компании — сводно)
    lines = BudgetLine.objects.filter(version=v).select_related("department", "account")
    if dept:
        lines = lines.filter(department__name=dept)
    rule_of: dict[str, list] = defaultdict(list)
    for l in lines:
        rule_of[l.account.code].append(l)
    manual: dict[tuple, dict] = {}          # (счёт, месяц) → разница ручной и расчёта, подразделения
    mq = BudgetValue.objects.filter(version=v, is_manual=True, source="PLAN")
    if dept:
        mq = mq.filter(department=dept)
    for code, m, d, amt, calc in mq.values_list("account_code", "month", "department", "amount", "calc_amount"):
        x = manual.setdefault((code, m), {"diff": 0.0, "depts": []})
        x["diff"] += (amt or 0) - (calc or 0)
        x["depts"].append(d)

    revenue = by_sec.get(21, vec())
    rev_total, rev_base = sum(revenue), base.get("s21", 0)
    rows = []

    def cells(values, code=""):
        out = []
        for i, x in enumerate(values):
            txt = _pct(x, revenue[i]) if unit == "pct" else (money(x) if round(x) else "")
            man = manual.get((code, i + 1)) if code else None
            tip = ""
            if man:
                tip = f"Ручная правка. По расчёту было {money(x - man['diff'])}"
                if not dept:
                    tip += " · " + ", ".join(man["depts"])
            out.append({"v": txt, "neg": round(x) < 0, "m": i + 1, "manual": bool(man), "tip": tip})
        return out

    def add(kind, label, values, bkey, *, code="", rid="", parent="", children=False, editable=False, pct=None):
        total = sum(values)
        b = base.get(bkey, 0.0)
        d, bad = _delta(total, b)
        ls = rule_of.get(code, []) if code else []
        chips = {l.chip for l in ls if l.chip}
        rows.append({
            "kind": kind, "label": label, "code": code, "id": rid, "children": children,
            "show": f"open['{parent}']" if parent else "true",
            "cells": pct if pct is not None else cells(values, code),
            "total": (_pct(total, rev_total) if unit == "pct" else money(total)) if round(total) else "",
            "neg": round(total) < 0,
            "base": (_pct(b, rev_base) if unit == "pct" else money(b)) if round(b) else "",
            "delta": d, "bad": bad,
            "editable": editable,
            "rule": (next(iter(chips)) if len(chips) == 1 else (f"разные ({len(ls)})" if ls else "")),
            "summary": ls[0].summary if len(ls) == 1 else "",
            "line_id": ls[0].pk if len(ls) == 1 else "",
            "n_lines": len(ls),
            "raw": [round(x, 2) for x in values] + [round(total, 2), round(b, 2)],
        })

    open_state = {}
    for key, title in SECTIONS:
        if key in TOTALS:
            values = [sum(by_sec.get(s, vec())[i] for s in TOTALS[key]) for i in range(12)]
            b = sum(base.get(f"s{s}", 0) for s in TOTALS[key])
            base[f"t{key}"] = b
            add("net", title, values, f"t{key}")
            if key in MARGINS:
                pct = [{"v": _pct(x, r), "neg": x < 0, "m": i + 1, "manual": False}
                       for i, (x, r) in enumerate(zip(values, revenue))]
                rows.append({"kind": "pctrow", "label": MARGINS[key], "code": "", "id": "", "children": False,
                             "show": "true", "cells": pct, "total": _pct(sum(values), rev_total),
                             "base": _pct(b, rev_base), "delta": "", "bad": False, "editable": False,
                             "rule": "", "summary": "", "line_id": "", "n_lines": 0,
                             "raw": [_pct(x, r) for x, r in zip(values, revenue)] + [_pct(sum(values), rev_total),
                                                                                   _pct(b, rev_base)]})
            continue
        if key not in by_sec and not base.get(f"s{key}"):
            continue
        sid = f"s{key}"
        open_state[sid] = True
        add("activity", title, by_sec.get(key, vec()), sid, code="", rid=sid, children=True)
        for gcode, gname in sorted(groups[key].items()):
            gid = f"g{gcode}"
            has = bool(subs.get(gcode))
            open_state[gid] = False
            add("article", gname, by_grp[gcode], f"g{gcode}", code=gcode if not has else "", rid=gid, parent=sid,
                children=has, editable=not has)
            for acode, aname in sorted(subs.get(gcode, {}).items()):
                add("sub", aname, by_acc[acode], f"a{acode}", code=acode, parent=gid, editable=True)
            if has and rule_of.get(gcode):          # строки прямо на группе
                add("sub", f"{gname} — прочее", [0.0] * 12, "", code=gcode, parent=gid, editable=True)
    for r in rows:
        if r["code"]:
            r["code_short"] = f"{r['code'][:4]}" + (f".{int(r['code'][4:])}" if r["code"][4:] != "000" else "")
    return {"rows": rows, "open_state": open_state, "revenue": rev_total, "revenue_base": rev_base,
            "ebitda": sum(sum(by_sec.get(s, vec())) for s in TOTALS["EBITDA"]),
            "ebitda_base": base.get("tEBITDA", 0.0),
            "net": sum(sum(by_sec.get(s, vec())) for s in TOTALS["NET"]), "net_base": base.get("tNET", 0.0),
            "gross": sum(sum(by_sec.get(s, vec())) for s in TOTALS["GROSS"]), "gross_base": base.get("tGROSS", 0.0)}
