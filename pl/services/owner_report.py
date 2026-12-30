"""План-факт по бюджетодержателю: его статьи по всем подразделениям (или одному), по месяцам и кварталам."""

from __future__ import annotations

from collections import defaultdict

from django.db.models import Max, Sum

QUARTERS = [(1, (1, 2, 3)), (2, (4, 5, 6)), (3, (7, 8, 9)), (4, (10, 11, 12))]
MONTHS = ["Янв", "Фев", "Мар", "Апр", "Май", "Июн", "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек"]


def build(owner, version, dept: str | None = None) -> dict:
    from gl.models import GLAccount

    from ..models import PLLine
    from ..models_budget import BudgetValue

    from ..models_owner import OwnerBudgetLine

    codes = owner.codes()
    if owner.department_id:
        dept = owner.department.name
        codes = sorted(set(codes) | set(OwnerBudgetLine.objects.filter(version=version, owner=owner)
                                        .values_list("account__code", flat=True)))
    accs = {a.code: a for a in GLAccount.objects.filter(code__in=codes)}
    year = version.year

    def sign(code):
        return 1 if accs[code].section == 21 else -1          # расходы — плюсом

    plan, fact = defaultdict(lambda: [0.0] * 12), defaultdict(lambda: [0.0] * 12)
    pq = BudgetValue.objects.filter(version=version, source="PLAN", account_code__in=codes)
    fq = PLLine.objects.filter(year=year, account_code__in=codes).exclude(source="ALLOC")
    if dept:
        pq, fq = pq.filter(department=dept), fq.filter(department=dept)
    for code, m, s in pq.values_list("account_code", "month").annotate(s=Sum("amount")):
        plan[code][m - 1] += sign(code) * (s or 0)
    for code, m, s in fq.values_list("account_code", "month").annotate(s=Sum("amount")):
        fact[code][m - 1] += sign(code) * (s or 0)
    last = PLLine.objects.filter(year=year).exclude(source="ALLOC").aggregate(m=Max("month"))["m"] or 0

    rows = []
    for code in sorted(set(plan) | set(fact)):
        p, f = plan[code], fact[code]
        if not any(abs(x) >= 1 for x in p + f):
            continue
        rows.append({"code": code, "name": accs[code].name, "plan": p, "fact": f})
    total = {"plan": [sum(r["plan"][i] for r in rows) for i in range(12)],
             "fact": [sum(r["fact"][i] for r in rows) for i in range(12)]}
    return {"rows": rows, "total": total, "last": last, "year": year}


def periods(mode: str, last: int) -> list[dict]:
    """Колонки: кварталы или месяцы; отклонение — только по закрытым месяцам (план на дату)."""
    if mode == "m":
        return [{"label": MONTHS[i], "months": (i + 1,), "closed": (i + 1,) if i + 1 <= last else ()}
                for i in range(12)]
    out = [{"label": f"{q} кв.", "months": ms, "closed": tuple(m for m in ms if m <= last)} for q, ms in QUARTERS]
    out.append({"label": "Год", "months": tuple(range(1, 13)), "closed": tuple(m for m in range(1, 13) if m <= last),
                "year": True})
    return out


def cell(series: dict, per: dict) -> dict:
    p = sum(series["plan"][m - 1] for m in per["months"])
    f = sum(series["fact"][m - 1] for m in per["months"])
    p_to = sum(series["plan"][m - 1] for m in per["closed"])
    dev = f - p_to if per["closed"] else None
    pct = (f / p_to - 1) * 100 if per["closed"] and abs(p_to) >= 1 else None
    return {"plan": p, "fact": f, "dev": dev, "pct": pct, "over": dev is not None and dev > 1,
            "partial": bool(per["closed"]) and len(per["closed"]) < len(per["months"])}


def workbook(owner, version, dept, mode) -> bytes:
    from core.reports.xlsx import Book, Col, Row

    data = build(owner, version, dept)
    pers = periods(mode, data["last"])
    book = Book(f"Бюджет «{owner.name}» {data['year']}: план-факт",
                subtitle=f"{version.name}" + (f" · {dept}" if dept else " · все подразделения"),
                params="₽ без НДС · расходы плюсом · отклонение = факт − план по закрытым месяцам", toc=False)
    sh = book.sheet("План-факт", f"{owner.name}: план-факт {data['year']}",
                    description=f"Факт загружен по {MONTHS[data['last'] - 1].lower() if data['last'] else '—'} "
                                f"{data['year']}. Плюс в отклонении — перерасход.")
    cols = [Col("Код", kind="code", width=9), Col("Статья", width=36)]
    for per in pers:
        cols += [Col(f"{per['label']} план", kind="money", width=12, total=True),
                 Col(f"{per['label']} факт", kind="money", width=12, total=True),
                 Col(f"{per['label']} откл.", kind="money", width=12, total=True)]

    def line(series):
        out = []
        for per in pers:
            c = cell(series, per)
            out += [round(c["plan"]) or None, round(c["fact"]) or None,
                    round(c["dev"]) if c["dev"] is not None and round(c["dev"]) else None]
        return out

    rows = [Row([r["code"], r["name"], *line(r)]) for r in data["rows"]]
    total = Row(["", "ИТОГО", *line(data["total"])], level="total")
    sh.table(cols, rows, total, freeze_cols=2)
    return book.save()


MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
              "ноября", "декабря"]


def doc_name(owner, version, dept=None) -> str:
    return f"План-факт {owner.name} {version.year} год" + (f" {dept}" if dept else "")


def doc_context(owner, version, dept=None, embed=False) -> dict:
    """План-факт держателя для делового документа: итоги на дату и по кварталам."""
    from django.conf import settings
    from django.utils import timezone

    from dashboard.admin.common import money

    from ..models_owner import OwnerApproval
    from .owner_book import _font_css

    from gl.models import GLAccount

    data = build(owner, version, dept)
    rev = bool(data["rows"]) and not GLAccount.objects.filter(code__in=[r["code"] for r in data["rows"]]) \
        .exclude(section=21).exists()
    last = data["last"] if data["year"] <= timezone.localdate().year else 0
    closed = tuple(range(1, last + 1))
    lim_pct, lim_abs = float(version.dev_pct or 0), float(version.dev_abs or 0)

    def f(x):
        return money(x) if round(x or 0) else "–"

    def dev_t(x):
        return (("+" if x > 0 else "−") + money(abs(x))) if x is not None and round(x) else "–"

    def ytd(series):
        p_year = sum(series["plan"])
        p_to = sum(series["plan"][m - 1] for m in closed)
        fact = sum(series["fact"][m - 1] for m in closed)
        dev = fact - p_to
        pct = (fact / p_to - 1) * 100 if abs(p_to) >= 1 else None
        return {"p_year": f(p_year), "p_to": f(p_to), "fact": f(fact), "dev": dev_t(dev) if closed else "–",
                "pct": f"{pct:+.0f}%" if pct is not None and round(dev) else "",
                "done": f"{100 * fact / p_year:.0f}%" if abs(p_year) >= 1 else "",
                "over": bool(closed) and (-dev if rev else dev) > 1 and (-dev if rev else dev) >= lim_abs
                and (pct is None or (-pct if rev else pct) >= lim_pct),
                "under": bool(closed) and (dev > 1 if rev else dev < -1), "dev_v": dev, "p_to_v": p_to, "fact_v": fact,
                "p_year_v": p_year}

    pers = periods("q", last)[:4]

    def quarters(series):
        out = []
        for per in pers:
            c = cell(series, per)
            bad = c["dev"] is not None and (c["dev"] < -1 if rev else c["over"])
            out.append({"plan": f(c["plan"]), "fact": f(c["fact"]) if per["closed"] else "",
                        "dev": dev_t(c["dev"]) if c["dev"] is not None else "", "over": bad,
                        "partial": c["partial"]})
        return out

    rows = [{**r, "ytd": ytd(r), "q": quarters(r)} for r in data["rows"]]
    total = {"ytd": ytd(data["total"]), "q": quarters(data["total"])}
    overs = sorted([r for r in rows if r["ytd"]["over"]], key=lambda r: r["ytd"]["dev_v"] if rev else -r["ytd"]["dev_v"])
    appr = OwnerApproval.of(version, owner)
    on = f"{MONTHS[last - 1].lower()} {data['year']}" if last else ""
    return {"owner": owner, "v": version, "dept": dept, "rev": rev, "rows": rows, "total": total, "overs": overs,
            "pers": pers, "last": last, "on": on, "status": appr.label(), "approved": appr.approved_at is not None,
            "company": getattr(settings, "UNFOLD", {}).get("SITE_TITLE", ""), "now": timezone.localtime(),
            "font_css": _font_css(embed), "file_name": doc_name(owner, version, dept),
            "limits": f"{lim_pct:.0f}% и не меньше {money(lim_abs)} ₽",
            "period": f"январь – {['январь', 'февраль', 'март', 'апрель', 'май', 'июнь', 'июль', 'август', 'сентябрь', 'октябрь', 'ноябрь', 'декабрь'][last - 1]} {data['year']}" if last else ""}


def doc_html(owner, version, dept=None, embed=False) -> str:
    from django.template.loader import render_to_string

    return render_to_string("pl/owner_report_print.html", doc_context(owner, version, dept, embed))


def doc_pdf(owner, version, dept=None) -> bytes:
    from django.template.loader import render_to_string

    from .owner_book import render_pdf

    ctx = doc_context(owner, version, dept, embed=True)
    return render_pdf(render_to_string("pl/owner_report_print.html", ctx),
                      f"{ctx['file_name']} · сценарий «{version.name}» · сформирован {ctx['now']:%d.%m.%Y}")
