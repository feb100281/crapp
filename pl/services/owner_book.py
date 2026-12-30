"""Бюджеты держателей на год: деньги по строкам, покрытие статей, деловой документ (PDF/Excel)."""

from __future__ import annotations

import base64
import tempfile
from datetime import date
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.db.models import Sum
from django.template.loader import render_to_string
from django.utils import timezone

from dashboard.admin.common import money
from gl.models import GLAccount, Section

from ..models import BudgetValue, BudgetVersion, PLLine
from ..models_owner import BudgetOwner, OwnerApproval, OwnerBudgetLine, OwnerSkip, OwnerStatus
from .owner_report import MONTHS, QUARTERS

MONTHS_FULL = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь",
               "Ноябрь", "Декабрь"]
PLANNED_SECTIONS = (Section.DIRECT, Section.OVERHEADS, Section.SGA, Section.OTHER, Section.FINANCE)
FONT_DIR = "fonts/pt-serif"
FONT_FILES = [(400, "normal"), (400, "italic"), (700, "normal"), (700, "italic")]


def version_for(year: int | None = None, pk=None) -> BudgetVersion | None:
    qs = BudgetVersion.objects.all()
    if pk:
        v = qs.filter(pk=pk).first()
        if v:
            return v
    year = year or timezone.localdate().year + 1
    return qs.filter(year=year).order_by("-is_main", "name").first()


def _k(v) -> list[float]:
    from .vat import rate_on

    return [1 + rate_on(date(v.year, m, 1)) / 100 for m in range(1, 13)]


def _fmt(x) -> str:
    return money(x) if round(x or 0) else "–"


def _sum(rows, key="cash") -> list[float]:
    out = [0.0] * 12
    for r in rows:
        for i, x in enumerate(r[key]):
            out[i] += x
    return out


def _quarters(vals) -> list[float]:
    return [sum(vals[m - 1] for m in ms) for _, ms in QUARTERS]


def approvals(v) -> dict:
    return {a.owner_id: a for a in OwnerApproval.objects.filter(version=v)}


def file_name(v, owner=None) -> str:
    return f"Бюджет {owner.name} {v.year} год" if owner else f"Бюджеты держателей {v.year} год"


def owners_data(v: BudgetVersion, owner_id=None) -> list[dict]:
    """Держатель → статьи → строки: деньги (как платим) и P&L (без НДС)."""
    from .budget_cash import vat_flags

    k = _k(v)
    lines = list(OwnerBudgetLine.objects.filter(version=v).select_related("owner", "account", "department")
                 .order_by("owner__sort", "owner__name", "account__code", "sort", "pk"))
    if owner_id:
        lines = [ln for ln in lines if str(ln.owner_id) == str(owner_id)]
    flags = vat_flags(v, {ln.account.code for ln in lines}) if lines else {}
    owners: dict[int, dict] = {}
    for ln in lines:
        vals = ln.values()
        if ln.vat_free:
            cash, pl, vat_label = vals, vals, "НДС нет"
        elif ln.with_vat:
            cash, pl, vat_label = vals, [x / k[i] for i, x in enumerate(vals)], "с НДС"
        else:
            add = flags.get(ln.account.code, False)
            cash = [x * k[i] if add else x for i, x in enumerate(vals)]
            pl, vat_label = vals, "+ НДС" if add else "без НДС"
        o = owners.setdefault(ln.owner_id, {"owner": ln.owner, "groups": {}, "rev": True})
        o["rev"] = o["rev"] and ln.account.section == Section.REVENUE
        g = o["groups"].setdefault(ln.account.code, {"code": ln.account.code, "name": ln.account.name, "rows": [],
                                                     "rev": ln.account.section == Section.REVENUE})
        g["rows"].append({"name": ln.name, "dept": ln.department.name, "note": ln.note, "vat": vat_label,
                          "cash": list(cash), "pl": list(pl)})
    out = []
    for o in owners.values():
        groups = sorted(o["groups"].values(), key=lambda g: (not g["rev"], g["code"]))
        for g in groups:
            g["cash"], g["pl"] = _sum(g["rows"]), _sum(g["rows"], "pl")
        inc = [g for g in groups if g["rev"]]
        exp = [g for g in groups if not g["rev"]] or inc      # только поступления — показываем их
        cash, pl = _sum(exp), _sum(exp, "pl")
        in_cash = _sum(inc)
        out.append({**o, "groups": groups, "cash": cash, "pl": pl, "mixed": bool(inc) and not o["rev"],
                    "year": sum(cash), "pl_year": sum(pl), "vat": sum(cash) - sum(pl),
                    "in_cash": in_cash, "in_year": sum(in_cash)})
    return out


def coverage(v: BudgetVersion) -> dict:
    """Статьи расходов с планом или фактом: запланированы держателем, у держателя пусто, без держателя."""
    from .budget import window_months

    accs = {a.code: a for a in GLAccount.objects.filter(section__in=PLANNED_SECTIONS, children__isnull=True)}
    plan = dict(BudgetValue.objects.filter(version=v, source="PLAN", account_code__in=accs)
                .values("account_code").annotate(s=Sum("amount")).values_list("account_code", "s"))
    months = window_months(v)
    fact = dict(PLLine.objects.filter(period__in=months, account_code__in=accs).exclude(source="ALLOC")
                .values("account_code").annotate(s=Sum("amount")).values_list("account_code", "s"))
    owner_of = {}
    for o in BudgetOwner.objects.filter(is_active=True, department__isnull=True):
        for code in o.codes():
            owner_of.setdefault(code, o)
    planned = {}
    for ln in OwnerBudgetLine.objects.filter(version=v).select_related("account"):
        planned[ln.account.code] = planned.get(ln.account.code, 0) + sum(ln.values())
    skip = set(OwnerSkip.objects.values_list("account__code", flat=True))
    empty, free = [], []
    for code, a in sorted(accs.items()):
        p, f = abs(plan.get(code) or 0), abs(fact.get(code) or 0)
        if code in skip or (not round(p) and not round(f)) or round(planned.get(code, 0)):
            continue
        row = {"code": code, "name": a.name, "plan": _fmt(p), "fact": _fmt(f), "plan_v": p,
               "owner": owner_of[code].name if code in owner_of else "",
               "owner_id": owner_of[code].pk if code in owner_of else None, "account_id": a.pk}
        (empty if code in owner_of else free).append(row)
    return {"empty": empty, "free": free, "count": len(empty) + len(free),
            "plan": _fmt(sum(r["plan_v"] for r in empty + free)),
            "window": f"{MONTHS[months[0].month - 1].lower()} {months[0].year} – "
                      f"{MONTHS[months[-1].month - 1].lower()} {months[-1].year}" if months else ""}


def card(user) -> dict | None:
    """Рабочий стол: бюджеты держателей на следующий год в деньгах."""
    from django.urls import reverse

    from config.perms import can_view

    if not can_view(user, "pl.budgetowner"):
        return None
    v = version_for()
    if v is None or not OwnerBudgetLine.objects.filter(version=v).exists():
        return None
    data = owners_data(v)
    exp = [o for o in data if not o["rev"]]
    income = [o for o in data if o["in_year"]]
    appr = approvals(v)
    rows = []
    for o in sorted([o for o in data if o["rev"]], key=lambda x: -x["year"]) + sorted(exp, key=lambda x: -x["year"]):
        a = appr.get(o["owner"].pk)
        rows.append({"name": o["owner"].name, "person": o["owner"].person, "rev": o["rev"],
                     "income": _fmt(o["in_year"]) if o["mixed"] else "",
                     "st": a.status if a else OwnerStatus.DRAFT, "st_label": a.label() if a else "черновик",
                     "q": [_fmt(x) for x in _quarters(o["cash"])], "year": _fmt(o["year"]),
                     "url": reverse("admin:pl_budgetowner_budget", args=[o["owner"].pk]) + f"?v={v.pk}"})
    exp_q = [sum(_quarters(o["cash"])[i] for o in exp) for i in range(4)]
    done = sum(1 for o in data if getattr(appr.get(o["owner"].pk), "status", "") == OwnerStatus.APPROVED)
    total_owners = BudgetOwner.objects.filter(is_active=True).count()
    cov = coverage(v)
    return {"year": str(v.year), "version": v.name, "rows": rows,
            "income": money(sum(o["in_year"] for o in income)) if income else "",
            "total": money(sum(o["year"] for o in exp)), "total_q": [_fmt(x) for x in exp_q],
            "approved": done, "entered": len(data), "missing": max(0, total_owners - len(data)),
            "gaps": cov["count"], "url": reverse("admin:pl_budgetowner_book") + f"?v={v.pk}"}


# ---------------------------------------------------------------- документ

def _font_css(embed: bool) -> str:
    faces = []
    for weight, style in FONT_FILES:
        for subset, rng in (("cyrillic", "U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116"),
                            ("latin", "U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,"
                                      "U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD")):
            name = f"{FONT_DIR}/pt-serif-{subset}-{weight}-{style}.woff2"
            if embed:
                path = finders.find(name)
                if not path:
                    continue
                src = "data:font/woff2;base64," + base64.b64encode(Path(path).read_bytes()).decode()
            else:
                src = settings.STATIC_URL + name
            faces.append(f"@font-face{{font-family:'PT Serif';font-style:{style};font-weight:{weight};"
                         f"font-display:block;src:url({src}) format('woff2');unicode-range:{rng}}}")
    return "\n".join(faces)


def context(v: BudgetVersion, owner_id=None, embed: bool = False) -> dict:
    data = owners_data(v, owner_id)
    status = v.get_status_display().lower()

    def cells(vals):
        return [_fmt(x) for x in vals]

    appr = approvals(v)
    owners = []
    for o in data:
        a = appr.get(o["owner"].pk) or OwnerApproval(version=v, owner=o["owner"])
        n = 0
        groups = []
        for g in o["groups"]:
            rows = []
            for r in g["rows"]:
                n += 1
                rows.append({**r, "n": n, "cells": cells(r["cash"]), "year": _fmt(sum(r["cash"]))})
            base = o["in_year"] if g["rev"] and o["mixed"] else o["year"]
            groups.append({**g, "rows": rows, "cells": cells(g["cash"]), "year": _fmt(sum(g["cash"])),
                           "q": cells(_quarters(g["cash"])), "pl_year": _fmt(sum(g["pl"])),
                           "share": f"{100 * sum(g['cash']) / base:.0f}%" if base else ""})
        owners.append({"owner": o["owner"], "rev": o["rev"], "status": a.label(), "approved": a.status == OwnerStatus.APPROVED,
                       "approved_by": a.approved_by, "groups": groups, "cells": cells(o["cash"]), "year": _fmt(o["year"]),
                       "q": cells(_quarters(o["cash"])), "pl_year": _fmt(o["pl_year"]), "vat": _fmt(o["vat"]),
                       "pl_q": cells(_quarters(o["pl"])), "mixed": o["mixed"], "dept": o["owner"].department,
                       "in_year": _fmt(o["in_year"]), "in_cells": cells(o["in_cash"]),
                       "in_q": cells(_quarters(o["in_cash"])),
                       "saldo": _fmt(o["in_year"] - o["year"]), "saldo_neg": o["in_year"] < o["year"]})
    exp = [o for o in data if not o["rev"]]
    total = [sum(o["cash"][i] for o in exp) for i in range(12)]
    pl_total = [sum(o["pl"][i] for o in exp) for i in range(12)]
    income = sum(o["in_year"] for o in data)
    single = owners[0]["owner"] if owner_id and owners else None
    return {"v": v, "status": status, "owners": owners, "single": single, "months": MONTHS,
            "company": getattr(settings, "UNFOLD", {}).get("SITE_TITLE", ""),
            "now": timezone.localtime(), "font_css": _font_css(embed),
            "total": {"year": _fmt(sum(total)), "q": cells(_quarters(total)), "pl_year": _fmt(sum(pl_total)),
                      "vat": _fmt(sum(total) - sum(pl_total))},
            "doc_title": f"Бюджет бюджетодержателя «{single.name}» на {v.year} год" if single
            else f"Бюджеты бюджетодержателей на {v.year} год",
            "income": _fmt(income) if round(income) else "",
            "approved_all": bool(owners) and all(o["approved"] for o in owners),
            "file_name": file_name(v, single)}


def html(v, owner_id=None, embed=False) -> str:
    return render_to_string("pl/owner_book_print.html", context(v, owner_id, embed))


def pdf(v, owner_id=None) -> bytes:
    ctx = context(v, owner_id, embed=True)
    return render_pdf(render_to_string("pl/owner_book_print.html", ctx),
                      f"{ctx['file_name']} · сценарий «{v.name}» · сформирован {ctx['now']:%d.%m.%Y}")


def render_pdf(page_html: str, footer_text: str) -> bytes:
    """Деловой документ: A4 альбомная, номера страниц внизу."""
    from django.utils.html import escape

    from dashboard.services.day_render import PdfUnavailable

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise PdfUnavailable("pip install playwright && playwright install chromium") from exc
    footer = ("<div style=\"width:100%;font:7.5pt Georgia,serif;color:#8a8a8a;padding:0 14mm;"
              "display:flex;justify-content:space-between\"><span>" + escape(footer_text) + "</span>"
              "<span>Страница <span class=\"pageNumber\"></span> из <span class=\"totalPages\"></span></span></div>")
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / "doc.html"
        f.write_text(page_html, encoding="utf-8")
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as exc:
                if "Executable doesn't exist" in str(exc):
                    raise PdfUnavailable("выполните в окружении проекта: playwright install chromium") from exc
                raise
            try:
                page = browser.new_page()
                page.goto(f.as_uri(), wait_until="networkidle")
                return page.pdf(format="A4", landscape=True, print_background=True, display_header_footer=True,
                                header_template="<span></span>", footer_template=footer,
                                margin={"top": "12mm", "bottom": "14mm", "left": "12mm", "right": "12mm"})
            finally:
                browser.close()


def workbook(v, owner_id=None) -> bytes:
    from core.reports.xlsx import Book, Col, Row

    data = owners_data(v, owner_id)
    ctx_title = (f"Бюджет «{data[0]['owner'].name}» на {v.year} год" if owner_id and data
                 else f"Бюджеты бюджетодержателей на {v.year} год")
    book = Book(ctx_title, subtitle=f"Сценарий «{v.name}» · {v.get_status_display().lower()}",
                params="₽ · деньги — как платим (с НДС, если он есть) · P&L — без НДС", toc=False)
    exp = [o for o in data if not o["rev"]]
    total = sum(o["year"] for o in exp)
    pl = sum(o["pl_year"] for o in exp)
    if not exp and data:
        total, pl = sum(o["year"] for o in data), sum(o["pl_year"] for o in data)
    book.kpi("Поступления за год" if not exp and data else "К оплате за год", total, "бюджет денег")
    book.kpi("в т.ч. НДС", total - pl)
    book.kpi("Расходы в P&L", pl, "без НДС")
    cols = [Col("№", kind="int", width=5), Col("Статья / строка", width=44, indent=True),
            Col("Подразделение", width=18), Col("НДС", width=9)]
    cols += [Col(m, kind="money", width=11) for m in MONTHS_FULL]
    cols += [Col("Итого год", kind="money", width=13, total=True), Col("P&L без НДС", kind="money", width=13),
             Col("Комментарий", width=30, wrap=True)]
    if len(data) > 1:
        sh = book.sheet("Сводка", f"Бюджеты держателей {v.year}", description="Деньги по держателям")
        scols = [Col("Бюджетодержатель", width=30), Col("Ответственный", width=24)]
        scols += [Col(f"{q} кв.", kind="money", width=13) for q, _ in QUARTERS]
        scols += [Col("Итого год", kind="money", width=14, total=True), Col("в т.ч. НДС", kind="money", width=13),
                  Col("P&L без НДС", kind="money", width=14)]
        rows = [Row([o["owner"].name + (" (поступления)" if o["rev"] else ""), o["owner"].person, *[round(x) for x in _quarters(o["cash"])],
                     round(o["year"]), round(o["vat"]), round(o["pl_year"])]) for o in data]
        tq = [sum(_quarters(o["cash"])[i] for o in exp) for i in range(4)]
        sh.table(scols, rows, Row(["ИТОГО РАСХОДЫ", "", *[round(x) for x in tq], round(total), round(total - pl),
                                   round(pl)], level="total"), freeze_cols=1)
    appr = approvals(v)
    for o in data:
        a = appr.get(o["owner"].pk) or OwnerApproval(version=v, owner=o["owner"])
        sh = book.sheet(o["owner"].name, f"Бюджет «{o['owner'].name}» {v.year}",
                        description=f"Ответственный: {o['owner'].person or '—'} · статус: {a.label()}")
        rows, n = [], 0
        for g in o["groups"]:
            rows.append(Row(["", f"{g['code']} {g['name']}" + (" — поступления" if g["rev"] and o["mixed"] else ""), "", "", *[round(x) or None for x in g["cash"]],
                             round(sum(g["cash"])), round(sum(g["pl"])), ""], level=1, bold=True))
            for r in g["rows"]:
                n += 1
                rows.append(Row([n, r["name"], r["dept"], r["vat"], *[round(x) or None for x in r["cash"]],
                                 round(sum(r["cash"])), round(sum(r["pl"])), r["note"]], indent=1))
        sh.table(cols, rows, Row(["", "ИТОГО к оплате", "", "", *[round(x) for x in o["cash"]], round(o["year"]),
                                  round(o["pl_year"]), ""], level="total"), freeze_cols=2)
    return book.save()
