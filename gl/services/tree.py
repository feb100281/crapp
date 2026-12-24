"""
Дерево плана счетов: Баланс / P&L → раздел → счёт → субсчёт.

Для счетов баланса — сальдо по журналу проводок.
Для счетов P&L — откуда заполняются (статьи ДДС из привязки P&L, продажи 1С,
ведомости) и сумма в P&L за последний год витрины.
"""

from __future__ import annotations

from collections import defaultdict

from django.apps import apps
from django.db.models import DecimalField, Sum, Value
from django.db.models.functions import Coalesce
from django.urls import reverse

from ..models.gl_account_model import GLAccount, Section

ZERO = Value(0, output_field=DecimalField(max_digits=18, decimal_places=2))

# счета P&L, которые заполняются не из ДДС
AUTO_SOURCES = {
    "2101": "Продажи 1С: товары",
    "2102": "Продажи 1С: товары комитентов (наша комиссия)",
    "2103": "Продажи 1С: услуги",
    "2201": "Продажи 1С: себестоимость",
    "2204": "Продажи 1С × % посредника",
    "2401001": "Расчётные ведомости",
    "2401002": "Взносы по сотрудникам",
    "2501": "Переоценка остатков (ДДС)",
}


def _money(v) -> str:
    return f"{v:,.0f}".replace(",", " ") if v and round(v) else ""


def _pl_data():
    """Привязка статей ДДС и суммы P&L — если приложение P&L подключено."""
    if not apps.is_installed("pl"):
        return {}, {}, None
    from pl.models import CFPLMap, PLLine, PLMode

    maps = defaultdict(list)
    url = reverse("admin:pl_cfplmap_changelist")
    for m in (CFPLMap.objects.filter(mode=PLMode.PL, account__isnull=False)
              .select_related("cf_item").order_by("cf_item__code")):
        maps[m.account_id].append({
            "label": f"{m.cf_item.code} · {m.cf_item.name}",
            "url": f"{url}?q={m.cf_item.code}",
        })
    year = PLLine.objects.order_by("-year").values_list("year", flat=True).first()
    sums = {}
    if year:
        for code, s in (PLLine.objects.filter(year=year).values_list("account_code")
                        .annotate(s=Sum("amount")).order_by()):
            sums[code] = s
        for code, s in (PLLine.objects.filter(year=year).values_list("group_code")
                        .annotate(s=Sum("amount")).order_by()):
            sums[f"g{code}"] = s
    return maps, sums, year


def build_tree() -> dict:
    accounts = list(
        GLAccount.objects.select_related("currency", "bank_account", "parent")
        .annotate(balance=Coalesce(Sum("lines__dt"), ZERO) - Coalesce(Sum("lines__cr"), ZERO))
        .order_by("code")
    )
    children = defaultdict(list)
    for a in accounts:
        if a.parent_id:
            children[a.parent_id].append(a)
    maps, sums, year = _pl_data()
    add_url = reverse("admin:gl_glaccount_add")
    report_url = reverse("admin:pl_plline_changelist") + f"?y={year}" if year else ""

    def sources(acc, subs):
        out = []
        auto = AUTO_SOURCES.get(acc.code) or AUTO_SOURCES.get(acc.code[:4] if acc.code.endswith("000") else "")
        if auto:
            out.append({"label": auto, "url": ""})
        for a in (acc, *subs):
            out.extend(maps.get(a.pk, []))
        return out

    def acc_row(acc, kind, rid, parents, subs=()):
        is_pl = acc.section > 20
        bal = acc.balance + sum((s.balance for s in subs), 0)
        src = sources(acc, subs) if is_pl else []
        pl_sum = (sums.get(acc.code) if acc.parent_id else sums.get(f"g{acc.code}")) if is_pl else None
        return {
            "kind": kind, "id": rid, "parents": parents, "level": len(parents),
            "code": acc.code if not acc.parent_id else f"{acc.code[:4]}.{int(acc.code[4:])}",
            "name": acc.name, "nature": "" if is_pl else acc.get_nature_display(),
            "extra": (acc.currency.code if acc.currency_id else "")
                     + (f" · {acc.bank_account.number}" if acc.bank_account_id else ""),
            "balance": "" if is_pl else _money(bal),
            "sources": src, "n_sources": len([s for s in src if s["url"]]),
            "pl_sum": _money(pl_sum), "pl_neg": bool(pl_sum and pl_sum < 0),
            "active": acc.is_active, "children": bool(subs),
            # переменный/постоянный — только для расходов до EBITDA
            "var": (("inherit" if acc.parent_id and acc.parent.is_variable else
                     ("yes" if acc.is_variable else "no")) if 22 <= acc.section <= 24 else ""),
            "var_url": reverse("admin:gl_glaccount_toggle_var", args=[acc.pk]) if 22 <= acc.section <= 24 else "",
            "edit_url": reverse("admin:gl_glaccount_change", args=[acc.pk]),
            "add_url": f"{add_url}?section={acc.section}&parent={acc.pk}" if kind == "item" else "",
            "search": " ".join([acc.code, acc.name] + [f"{c.code} {c.name}" for c in subs]
                               + [s["label"] for s in src]).lower(),
        }

    rows, open_state = [], {}
    tops = [a for a in accounts if not a.parent_id]
    for st_key, st_name, cond in (("b", "Баланс", lambda s: s < 20), ("p", "P&L — прибыли и убытки", lambda s: s > 20)):
        sid = f"st{st_key}"
        open_state[sid] = True
        st_row = {"kind": "activity", "id": sid, "parents": [], "level": 0, "name": st_name,
                  "code": "1" if st_key == "b" else "2", "children": True, "search": ""}
        rows.append(st_row)
        for section, section_name in Section.choices:
            if not cond(section):
                continue
            part = [a for a in tops if a.section == section]
            did = f"sec{section}"
            open_state[did] = True
            sec_sum = sum((sums.get(f"g{a.code}") or 0) for a in part) if section > 20 else None
            sec_row = {
                "kind": "direction", "id": did, "parents": [sid], "level": 1, "name": section_name,
                "code": str(section), "children": bool(part),
                "pl_sum": _money(sec_sum), "pl_neg": bool(sec_sum and sec_sum < 0),
                "add_url": f"{add_url}?section={section}", "search": "",
            }
            rows.append(sec_row)
            for acc in part:
                subs = children.get(acc.pk, [])
                iid = f"i{acc.pk}"
                open_state[iid] = False
                row = acc_row(acc, "item", iid, [sid, did], subs)
                rows.append(row)
                sec_row["search"] += " " + row["search"]
                for sub in subs:
                    rows.append(acc_row(sub, "sub", f"s{sub.pk}", [sid, did, iid]))
            st_row["search"] += " " + sec_row["search"]

    for row in rows:
        row["show"] = " && ".join(f"open['{p}']" for p in row["parents"]) or "true"

    return {
        "rows": rows,
        "open_state": open_state,
        "add_url": add_url,
        "year": year,
        "report_url": report_url,
        "map_url": reverse("admin:pl_cfplmap_changelist") if apps.is_installed("pl") else "",
        "counts": {"accounts": len(tops), "subs": len(accounts) - len(tops)},
    }
