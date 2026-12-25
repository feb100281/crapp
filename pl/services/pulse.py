"""
Финансовый пульс: цифры для рабочего стола, «что требует внимания» и сигналы план-факта.
Используется рабочим столом и рассылкой (Telegram / почта).
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date

from django.db.models import Sum
from django.urls import reverse

from dashboard.admin.common import money

from ..models import BudgetValue, PLLine, PLSource
from .budget import MONTHS
from .budget_pf import main_version
from .seed import COMMON, COMPANY

COST_SECTIONS = (22, 23, 24)
NEAR = 0.9                      # «близко»: израсходовано 90% бюджета месяца


@dataclass
class Signal:
    level: str                  # bad · warn · info · ok
    icon: str
    title: str
    note: str = ""
    url: str = ""
    dept: str = ""              # для подписок по подразделению
    key: str = ""               # чтобы не слать одно и то же повторно
    value: float = 0.0


@dataclass
class Pulse:
    on: date
    kpis: list[dict] = field(default_factory=list)
    signals: list[Signal] = field(default_factory=list)
    budget: str = ""

    @property
    def bad(self) -> int:
        return sum(s.level == "bad" for s in self.signals)


def _url(name: str, query: str = "") -> str:
    try:
        return reverse(name) + (f"?{query}" if query else "")
    except Exception:
        return ""


TITLE = "Управленческая сводка"


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 10 < n < 20:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def title() -> str:
    from django.conf import settings

    return getattr(settings, "DIGEST_TITLE", "") or TITLE


BANK_SHORT = (("СБЕРБАНК", "Сбер"), ("ВТБ", "ВТБ"), ("ГПБ", "Газпромбанк"), ("САНКТ-ПЕТЕРБУРГ", "Банк СПб"),
              ("АЛЬФА", "Альфа"), ("ОТП", "ОТП"), ("ФИНАМ", "Финам"), ("ЛОКО", "Локо"), ("СОВКОМ", "Совкомбанк"),
              ("БАКАЙ", "Бакай"), ("ТОЧКА", "Точка"), ("ТИНЬКОФФ", "Т-Банк"), ("Т-БАНК", "Т-Банк"))


def _bank(name: str) -> str:
    up = (name or "").upper()
    return next((short for key, short in BANK_SHORT if key in up), name or "—")


def money_rows(on: date) -> list[dict]:
    """Где деньги: касса отдельно, банки по рублям, валюта отдельной строкой с суммой в валюте."""
    from django.db.models import Sum as S

    from dashboard.models import CashBalance

    rows = {}
    for bank, cur, rub, amt in (CashBalance.objects.filter(date=on).values_list("bank_name", "currency")
                                .annotate(r=S("eb_rub"), a=S("base_eb"))):
        if not round(rub or 0):
            continue
        if bank == "Касса":
            key, label = "cash", "Касса"
        elif cur == "RUB":
            key, label = f"b:{_bank(bank)}", _bank(bank)
        else:
            key, label = f"c:{_bank(bank)}:{cur}", f"{_bank(bank)} · {cur}"
        r = rows.setdefault(key, {"label": label, "rub": 0.0, "cur": cur if cur != "RUB" else "", "amt": 0.0})
        r["rub"] += rub or 0
        r["amt"] += amt or 0
    out = sorted(rows.values(), key=lambda r: (r["label"] != "Касса", -r["rub"]))
    try:
        from treasury.services.cash_month_report import loaded_to

        cash_to = loaded_to()
    except Exception:
        cash_to = None
    for r in out:
        r["text"] = money(r["rub"])
        r["cur_text"] = f"{money(r['amt'])} {r['cur']}" if r["cur"] else ""
        if r["label"] == "Касса" and cash_to and cash_to != on:
            r["cur_text"] = f"по {cash_to:%d.%m}"
    return out


def _last_day() -> date:
    """Дата последней банковской выписки: касса и переоценка валюты идут своими датами."""
    from django.db.models import Max

    from dashboard.models import CashBalanceDay, CashFlow

    d = CashFlow.objects.filter(source__in=("BANK", "FEE")).aggregate(d=Max("date"))["d"]
    return d or CashBalanceDay.objects.order_by("-date").values_list("date", flat=True).first() or date.today()


# ----------------------------------------------------------------------
# план-факт


def plan_fact_signals(on: date) -> tuple[list[Signal], dict]:
    """Месяц с начала до даты: расходы по подразделению × группе против бюджета месяца; выручка против темпа."""
    v = main_version(on.year)
    if v is None:
        return [], {}
    m = on.month
    days = calendar.monthrange(on.year, m)[1]
    elapsed = on.day / days
    thr_pct, thr_abs = float(v.dev_pct) / 100, float(v.dev_abs)
    pf_url = _url("admin:pl_plline_changelist", f"y={on.year}&mode=d&pf=dev&p={on:%Y-%m}")

    def grouped(qs):
        out = {}
        for d, sec, g, gn, s in (qs.exclude(source="ALLOC").values_list("department", "section", "group_code",
                                                                        "group_name").annotate(s=Sum("amount"))):
            k = (COMPANY if d == COMMON else d, sec, g)       # в бюджете нераспределённое — в «Общих»
            prev = out.get(k, (gn, 0.0))
            out[k] = (gn, prev[1] + (s or 0))
        return out

    from ..models import BudgetLine, BudgetMethod

    lumpy = {(d, (code[:4] + "000")) for d, code in BudgetLine.objects.filter(
        version=v, method__in=(BudgetMethod.FIXED, BudgetMethod.ANNUAL)).values_list("department__name", "account__code")}
    fact = grouped(PLLine.objects.filter(year=on.year, month=m))
    plan = grouped(BudgetValue.objects.filter(version=v, year=on.year, month=m))
    out = []
    for k in set(fact) | set(plan):
        dept, sec, g = k
        if sec not in COST_SECTIONS:
            continue
        name = (plan.get(k) or fact.get(k))[0]
        f, p = -fact.get(k, ("", 0.0))[1], -plan.get(k, ("", 0.0))[1]
        if f <= 0:
            continue
        over = f - p
        if p > 0 and over > max(thr_abs, p * thr_pct):
            out.append(Signal("bad", "trending_up", f"{dept}: «{name}» сверх бюджета месяца",
                              f"{money(f)} при бюджете {money(p)} · +{money(over)} ({over / p * 100:.0f}%)",
                              pf_url, dept, f"over:{on:%Y-%m}:{dept}:{g}", over))
        elif p > 0 and f >= p * NEAR and elapsed < 0.85 and f > thr_abs and (dept, g) not in lumpy:
            out.append(Signal("warn", "speed", f"{dept}: «{name}» — {f / p * 100:.0f}% бюджета месяца",
                              f"израсходовано {money(f)} из {money(p)}, а прошло {elapsed * 100:.0f}% месяца",
                              pf_url, dept, f"near:{on:%Y-%m}:{dept}:{g}", f / p))
        elif p <= 0 and f > thr_abs:
            out.append(Signal("warn", "help", f"{dept}: «{name}» — расход без бюджета",
                              f"{money(f)} в {MONTHS[m - 1]}, в бюджете этой строки нет", pf_url, dept,
                              f"noplan:{on:%Y-%m}:{dept}:{g}", f))

    # выручка: темп против плана месяца
    rev_f = sum(x[1] for k, x in fact.items() if k[1] == 21)
    rev_p = sum(x[1] for k, x in plan.items() if k[1] == 21)
    if rev_p > 0 and elapsed >= 0.25:
        pace = rev_f / (rev_p * elapsed)
        if pace < 0.85:
            out.append(Signal("warn", "trending_down", "Выручка отстаёт от плана месяца",
                              f"{money(rev_f)} за {on.day} дн. · темп {pace * 100:.0f}% плана · план месяца "
                              f"{money(rev_p)}", pf_url, "", f"rev:{on:%Y-%m}", pace))
    out.sort(key=lambda s: (s.level != "bad", -abs(s.value) if s.level == "bad" else 0))
    return out, {"version": v, "rev_f": rev_f, "rev_p": rev_p, "elapsed": elapsed}


# ----------------------------------------------------------------------
# пульс целиком


def build(user=None, finance: bool = True) -> Pulse:
    """finance=False — только деньги и качество данных (для пользователей без доступа к P&L и бюджету)."""
    from dashboard.models import CashBalanceDay

    on = _last_day()
    p = Pulse(on=on)

    # --- деньги: банки, касса, валюта
    bal = CashBalanceDay.objects.filter(date=on).values_list("eb_rub", flat=True).first() or 0
    try:
        from treasury.services.cash_month_report import loaded_to

        cash_to = loaded_to()
    except Exception:
        cash_to = None
    sub = f"выписки на {on:%d.%m.%Y}"
    if cash_to and cash_to != on:
        sub += f" · касса по {cash_to:%d.%m.%Y}"
    p.kpis.append({"label": "Деньги — всего", "value": money(bal), "sub": sub + " · в рублях по курсу ЦБ",
                   "tone": "plain", "rows": money_rows(on),
                   "url": _url("admin:dashboard_cashbalanceday_changelist"), "icon": "account_balance_wallet"})

    if not finance:
        p.signals = [s for s in _data_signals(on) if s.key.startswith(("check:", "gap:", "stale:", "cash:"))]
        return p

    # --- план-факт месяца и года
    signals, pf = plan_fact_signals(on)
    v = pf.get("version")
    if v:
        p.budget = f"{v.year} · {v.name}"
        rev_f, rev_p, el = pf["rev_f"], pf["rev_p"], pf["elapsed"]
        p.kpis.append({
            "label": f"Выручка · {MONTHS[on.month - 1]} {on.year}",
            "value": money(rev_f), "tone": "plain" if not rev_p or rev_f >= rev_p * el * 0.95 else "neg",
            "sub": (f"{rev_f / rev_p * 100:.0f}% плана месяца · прошло {el * 100:.0f}% месяца" if rev_p
                    else "в бюджете выручки нет"),
            "url": _url("admin:pl_plline_changelist", f"y={on.year}&mode=m&pf=plan"), "icon": "point_of_sale"})
        ytd = list(range(1, on.month))
        if ytd:
            nets = (21, 22, 23, 24)
            ef = PLLine.objects.filter(year=on.year, month__in=ytd, section__in=nets).exclude(
                source=PLSource.ALLOC).aggregate(s=Sum("amount"))["s"] or 0
            ep = BudgetValue.objects.filter(version=v, month__in=ytd, section__in=nets).exclude(
                source="ALLOC").aggregate(s=Sum("amount"))["s"] or 0
            p.kpis.append({"label": f"EBITDA {MONTHS[0]}–{MONTHS[ytd[-1] - 1]}", "value": money(ef),
                           "tone": "plain" if ef >= ep else "neg",
                           "sub": f"план {money(ep)} · {'+' if ef - ep >= 0 else '−'}{money(abs(ef - ep))}",
                           "url": _url("admin:pl_plline_changelist", f"y={on.year}&mode=m&pf=dev"),
                           "icon": "monitoring"})
        try:
            from .budget_cash import cash_budget

            cb = cash_budget(v)
            low = cb["low_value"]
            p.kpis.append({"label": "Минимальный остаток по бюджету", "value": money(low),
                           "tone": "plain" if low >= 0 else "neg",
                           "sub": f"конец {MONTHS[cb['low']]} · {'кассовый разрыв' if low < 0 else 'запас есть'}",
                           "url": reverse("admin:pl_budget_cash", args=[v.pk]),
                           "icon": "savings"})
            if low < 0:
                signals.append(Signal("bad", "warning", f"Кассовый разрыв по бюджету денег в {MONTHS[cb['low']]}",
                                      f"минимальный остаток {money(low)}",
                                      reverse("admin:pl_budget_cash", args=[v.pk]), "", f"cbgap:{v.pk}", low))
        except Exception:
            pass
    else:
        p.kpis.append({"label": "Бюджет", "value": "нет", "tone": "plain",
                       "sub": f"на {on.year} год бюджета нет — план-факт и сигналы появятся после создания",
                       "url": _url("admin:pl_budget_new"), "icon": "request_quote"})

    data = _data_signals(on)
    urgent = [s for s in data if s.key.startswith(("check:", "gap:"))]       # сверка и пропуски — первыми
    p.signals = urgent + signals + [s for s in data if s not in urgent]
    return p


def _data_signals(on: date) -> list[Signal]:
    """Качество данных: сверка остатков, свежесть выписок и кассы, неразнесённое, привязки, «Не распределено»."""
    out = []
    try:
        from dashboard.models.cash_check_model import CashCheck

        check_url = _url("admin:dashboard_cashcheck_changelist")
        for c in CashCheck.objects.all():
            diff = c.diff_rub or 0
            is_cash = c.bank_name == "Касса"
            if abs(diff) >= 1:
                who = "Касса не сходится с 1С" if is_cash else \
                    f"Остаток не сходится с выпиской: {c.account_name or _bank(c.bank_name)}"
                note = (f"расхождение {money(diff, True)} ₽ на {c.stmt_to:%d.%m.%Y}" if c.stmt_to else
                        f"расхождение {money(diff, True)} ₽")
                if is_cash:
                    note += " — сальдо карточки 50 ≠ сумма загруженных операций; перезагрузите карточку 50"
                out.append(Signal("bad", "error", who, note, check_url, key=f"check:{c.ba_id}:{round(diff)}",
                                  value=diff))
            if (c.gap_count or 0) > 0 and not is_cash:
                out.append(Signal("bad", "event_busy",
                                  f"Разрыв в выписках: {c.account_name or _bank(c.bank_name)}",
                                  f"{c.gap_count} {plural(c.gap_count, 'пропуск', 'пропуска', 'пропусков')}: {c.gaps or ''}"[:160], check_url,
                                  key=f"gap:{c.ba_id}:{c.gap_count}"))
    except Exception:
        pass
    try:
        from dashboard.models import CashBalance

        stale = list(CashBalance.objects.filter(date=on, stale=True).exclude(bank_name="Касса")
                     .values_list("bank_name", "account_name", "stmt_to").order_by("stmt_to"))
        if stale:
            names = "; ".join((a or _bank(b)) + (f" — по {d:%d.%m}" if d else "")
                              for b, a, d in stale[:5]) + ("…" if len(stale) > 5 else "")
            out.append(Signal("warn", "sync_problem", f"Нет свежих выписок: {len(stale)} {plural(len(stale), 'счёт', 'счёта', 'счетов')}", names,
                              _url("admin:dashboard_cashbalanceday_changelist"), key=f"stale:{on}"))
    except Exception:
        pass
    try:
        from treasury.services.cash_month_report import loaded_to

        cash_to = loaded_to()
        if cash_to and (on - cash_to).days > 7:
            out.append(Signal("info", "payments", f"Касса загружена по {cash_to:%d.%m.%Y}",
                              "запросите у бухгалтера карточку 50 за следующие дни",
                              _url("admin:treasury_cashline_changelist"), key=f"cash:{cash_to}"))
    except Exception:
        pass
    try:
        from ..models import Employee
        from .staff_new import new_ids

        ids = new_ids(3)                         # три месяца — чтобы новичок не пропал из сигнала
        if ids:
            names = list(Employee.objects.filter(pk__in=ids).order_by("name").values_list("name", flat=True))
            out.append(Signal("info", "person_add", f"Новые сотрудники офиса: {len(names)}",
                              "проверьте, к какому подразделению P&L они относятся: " + ", ".join(names[:5]) + ("…" if len(names) > 5 else ""),
                              _url("admin:pl_employee_changelist", "new=1"), key=f"staff:{len(names)}:{max(ids)}"))
    except Exception:
        pass
    try:
        from treasury.models.bs_line_model import BSLine

        qs = BSLine.objects.filter(op_date__year=on.year, allocs__isnull=True)
        n = qs.count()
        if n:
            s = qs.aggregate(s=Sum("amount"))["s"] or 0
            out.append(Signal("warn", "rule", f"Не разнесено строк выписок: {n}", f"на {money(s)} ₽ с начала года",
                              _url("admin:treasury_bsline_changelist", "alloc=no"), key=f"unalloc:{n}"))
    except Exception:
        pass
    try:
        from ..admin.refs_admin import _cf_turnover, _group_ids, _map_state
        from ..models import CFPLMap

        turnover, groups = _cf_turnover(), _group_ids()
        bad = [m for m in CFPLMap.objects.select_related("cf_item").filter(cf_item__children__isnull=True)
               if _map_state(m, turnover.get(m.cf_item.code, 0.0), groups) in ("none", "noacc", "new")]
        if bad:
            out.append(Signal("warn", "link_off", f"Статьи ДДС без счёта P&L: {len(bad)}",
                              ", ".join(m.cf_item.name for m in bad[:3]) + ("…" if len(bad) > 3 else ""),
                              _url("admin:pl_cfplmap_changelist", "state=problem"), key=f"map:{len(bad)}"))
    except Exception:
        pass
    un = PLLine.objects.filter(year=on.year, department=COMMON).exclude(source=PLSource.ALLOC) \
        .aggregate(s=Sum("amount"))["s"] or 0
    if abs(un) >= 100000:
        out.append(Signal("info", "call_split", f"Не распределено по подразделениям: {money(abs(un))} ₽",
                          "с начала года — привяжите к магазинам правилами или в P&L",
                          _url("admin:pl_plline_changelist", f"y={on.year}&mode=d&alloc=0"), key=f"common:{on.year}"))
    return out


# ----------------------------------------------------------------------
# тексты рассылки


def digest_text(p: Pulse, signals: list[Signal], html: bool, base_url: str = "", full: bool = True) -> str:
    """Сводка: текст для Telegram (его HTML-разметка) или письмо."""
    from html import escape as e

    mark = {"bad": "🔴", "warn": "🟠", "info": "🔵", "ok": "🟢"}
    if not html:
        return _tg_text(p, signals, base_url, full, mark)

    # письмо: таблицы и инлайн-стили — так оно одинаково выглядит в Gmail, Outlook и на телефоне
    navy, muted, line = "#0B1F6A", "#6b7280", "#e5e9ef"
    color = {"bad": "#b54a3f", "warn": "#b8862e", "info": "#102EA0"}
    parts = [f"""<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f5f8;
padding:24px 0;font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;color:#111827"><tr><td align="center">
<table role="presentation" width="640" cellpadding="0" cellspacing="0" style="background:#fff;max-width:640px;width:100%">
<tr><td style="background:{navy};padding:22px 28px;color:#fff">
<div style="font-size:11px;letter-spacing:.12em;text-transform:uppercase;opacity:.75">{e(title())}</div>
<div style="font-size:22px;font-weight:700;margin-top:4px">Данные на {p.on:%d.%m.%Y}</div>
{f'<div style="font-size:12px;opacity:.75;margin-top:4px">бюджет {e(p.budget)}</div>' if p.budget else ''}
</td></tr>"""]
    if full and p.kpis:
        cells = []
        for k in p.kpis:
            neg = k.get("tone") == "neg"
            rows = "".join(
                f'<div style="font-size:12px;color:{muted};margin-top:2px">{e(r["label"])}: '
                f'<span style="color:#111827">{e(r["text"])}</span>'
                f'{(" · " + e(r["cur_text"])) if r["cur_text"] else ""}</div>' for r in (k.get("rows") or []))
            cells.append(f"""<td width="50%" valign="top" style="padding:14px 16px;border:1px solid {line}">
<div style="font-size:10.5px;letter-spacing:.06em;text-transform:uppercase;color:{muted};font-weight:600">{e(k['label'])}</div>
<div style="font-size:22px;font-weight:700;margin-top:4px;color:{'#b54a3f' if neg else navy}">{e(k['value'])}</div>
<div style="font-size:12px;color:{muted};margin-top:2px">{e(k.get('sub') or '')}</div>{rows}</td>""")
        grid = "".join(f"<tr>{''.join(cells[i:i + 2])}</tr>" for i in range(0, len(cells), 2))
        parts.append(f'<tr><td style="padding:20px 28px 4px"><table role="presentation" width="100%" '
                     f'cellpadding="0" cellspacing="0" style="border-collapse:collapse">{grid}</table></td></tr>')
    parts.append(f'<tr><td style="padding:18px 28px 6px;font-size:13px;font-weight:700;color:{navy};'
                 f'text-transform:uppercase;letter-spacing:.06em">Требует внимания</td></tr>')
    if signals:
        for s in signals:
            href = f"{base_url}{s.url}" if base_url and s.url else ""
            t = f'<a href="{href}" style="color:#111827;text-decoration:none">{e(s.title)}</a>' if href else e(s.title)
            parts.append(f"""<tr><td style="padding:4px 28px"><div style="border-left:3px solid {color.get(s.level, line)};
background:#f7f9fb;padding:9px 12px"><div style="font-size:13.5px;font-weight:600">{t}</div>
{f'<div style="font-size:12px;color:{muted};margin-top:2px">{e(s.note)}</div>' if s.note else ''}</div></td></tr>""")
    else:
        parts.append(f'<tr><td style="padding:4px 28px;font-size:13.5px;color:#1a7a5e">Превышений бюджета нет</td></tr>')
    if base_url:
        parts.append(f"""<tr><td style="padding:22px 28px 6px"><a href="{base_url}/admin/" style="background:{navy};color:#fff;
text-decoration:none;padding:11px 18px;font-size:13px;font-weight:600;display:inline-block">Открыть рабочий стол</a></td></tr>""")
    parts.append(f"""<tr><td style="padding:18px 28px 24px;font-size:11.5px;color:{muted};border-top:1px solid {line}">
Сводка отправлена после проверки данных. Настройки получателей — в разделе «Рассылка».</td></tr>
</table></td></tr></table>""")
    return "".join(parts)


# ----------------------------------------------------------------------
# сводки для шапки рабочего стола


def hero_dds(on: date) -> dict | None:
    """ДДС месяца по дату: поступления, платежи, чистый поток, крупнейшие статьи выплат."""
    from dashboard.models.cash_flow_model import CashFlow

    qs = CashFlow.objects.filter(period=f"{on:%Y-%m}", is_conversion=False, activity__in=(1, 2, 3))
    inflow = qs.filter(amount_rub__gt=0).aggregate(s=Sum("amount_rub"))["s"] or 0
    outflow = qs.filter(amount_rub__lt=0).aggregate(s=Sum("amount_rub"))["s"] or 0
    if not inflow and not outflow:
        return None
    top = list(qs.filter(amount_rub__lt=0).exclude(article_name__isnull=True).values_list("article_name")
               .annotate(s=Sum("amount_rub")).order_by("s")[:3])
    return {"title": f"ДДС · {MONTHS[on.month - 1]} {on.year} по {on:%d.%m}", "in": money(inflow),
            "out": money(-outflow), "net": money(inflow + outflow), "neg": inflow + outflow < 0,
            "top": [{"name": n, "v": money(-s), "raw": -s} for n, s in top],
            "url": ""}


def hero_pl() -> dict | None:
    """P&L последнего закрытого месяца против предыдущего."""
    from .budget import _shift, default_window

    m = default_window()[1]
    prev = _shift(m, -1)

    def totals(d):
        rows = dict(PLLine.objects.filter(year=d.year, month=d.month).exclude(source=PLSource.ALLOC)
                    .values_list("section").annotate(s=Sum("amount")))
        rev = rows.get(21, 0.0)
        gross = rev + rows.get(22, 0.0)
        ebitda = gross + rows.get(23, 0.0) + rows.get(24, 0.0)
        return rev, gross, ebitda

    rev, gross, ebitda = totals(m)
    if not rev:
        return None
    prev_rev, _, prev_e = totals(prev)

    def delta(a, b):
        if not b:
            return ""
        d = (a - b) / abs(b) * 100
        return f"{'+' if d >= 0 else '−'}{abs(d):.0f}% к {MONTHS[prev.month - 1]}"

    return {"title": f"P&L · {MONTHS[m.month - 1]} {m.year}", "rev": money(rev), "rev_d": delta(rev, prev_rev),
            "margin": f"{gross / rev * 100:.1f}%".replace(".", ","), "ebitda": money(ebitda),
            "ebitda_neg": ebitda < 0, "ebitda_d": delta(ebitda, prev_e),
            "ebitda_pct": f"{ebitda / rev * 100:.1f}%".replace(".", ","),
            "url": _url("admin:pl_plline_changelist", f"y={m.year}&mode=m")}


# ----------------------------------------------------------------------
# Telegram: моноширинные таблицы в <pre>, ширина под экран телефона

TG_W = 30
DAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
              "октября", "ноября", "декабря"]


def _row(label: str, value: str, w: int = TG_W) -> str:
    label = label if len(label) + len(value) + 1 <= w else label[: w - len(value) - 2] + "…"
    return label + " " * max(1, w - len(label) - len(value)) + value


def _neg(t: str) -> str:
    return "−" + t[1:-1] if t.startswith("(") and t.endswith(")") else t.replace("-", "−")


def _neg_all(t: str) -> str:
    import re as _re

    return _re.sub(r"\(([\d\s ]+)\)", lambda m: "−" + m.group(1), t)


def _mln(x: float) -> str:
    a = abs(x)
    if a >= 1e6:
        return f"{x / 1e6:.1f} млн".replace(".", ",")
    if a >= 1e3:
        return f"{x / 1e3:.0f} тыс"
    return f"{x:.0f}"


def _short_acc(text: str) -> str:
    """«БАНК ВТБ П · CNY · …0443 — по 02.12» → «ВТБ · CNY · …0443 — по 02.12»."""
    if " · " not in text:
        return text
    head, tail = text.split(" · ", 1)
    return f"{_bank(head)} · {tail}"


def _tg_text(p: Pulse, signals: list[Signal], base_url: str, full: bool, mark: dict) -> str:
    from html import escape as e
    from datetime import date as _d

    today = _d.today()
    out = [f"📊 <b>{e(title())}</b>",
           f"<i>{DAYS[today.weekday()]}, {today.day} {MONTHS_GEN[today.month - 1]} · данные на {p.on:%d.%m}</i>"]

    if full:
        money_k = next((k for k in p.kpis if k.get("rows") is not None), None)
        if money_k:
            rows = money_k.get("rows") or []
            total = sum(r["rub"] for r in rows) or 1
            main = [r for r in rows if abs(r["rub"]) >= max(10000, total * 0.002)]
            rest = [r for r in rows if r not in main]
            lines = []
            for r in main:
                lab = r["label"] + ("*" if r["label"] == "Касса" and r["cur_text"] else "")
                lines.append(_row(lab, _neg(r["text"])))
            if rest:
                lines.append(_row(f"Прочие ({len(rest)})", money(sum(r["rub"] for r in rest))))
            out += ["", f"💰 <b>Деньги — {e(money_k['value'])} ₽</b>", "<pre>" + e("\n".join(lines)) + "</pre>"]
            notes = [f"выписки на {p.on:%d.%m}"]
            cash = next((r for r in rows if r["label"] == "Касса" and r["cur_text"]), None)
            if cash:
                notes.append(f"*касса {cash['cur_text']}")
            cur = [f"{r['cur_text']} ({r['label'].split(' · ')[0]})" for r in main if r["cur"]]
            if cur:
                notes.append("в валюте: " + ", ".join(cur))
            out.append("<i>" + e(" · ".join(notes)) + "</i>")

        try:
            d = hero_dds(p.on)
        except Exception:
            d = None
        if d:
            lines = [_row("Поступления", "+" + d["in"]), _row("Платежи", "−" + d["out"]),
                     "─" * TG_W, _row("Чистый поток", _neg(d["net"]) if d["neg"] else "+" + d["net"])]
            out += ["", f"🔄 <b>{e(d['title'])}</b>", "<pre>" + e("\n".join(lines)) + "</pre>"]
            if d["top"]:
                out.append("<i>больше всего ушло:</i> " + e(" · ".join(f"{t['name']} {_mln(t['raw'])}" for t in d["top"])))

        try:
            pl = hero_pl()
        except Exception:
            pl = None
        if pl:
            def dd(x):
                return f"  {x.split(' к ')[0]}" if x else ""
            lines = [_row("Выручка", _neg(pl["rev"])) + dd(pl["rev_d"]),
                     _row("Валовая маржа", _neg(pl["margin"])),
                     _row("EBITDA", _neg(pl["ebitda"])) + dd(pl["ebitda_d"]),
                     _row("EBITDA, % выручки", _neg(pl["ebitda_pct"]))]
            out += ["", f"📑 <b>{e(pl['title'])}</b>", "<pre>" + e("\n".join(lines)) + "</pre>"]
            prev = pl["rev_d"].split(" к ")[-1] if pl["rev_d"] else ""
            if prev:
                out.append(f"<i>изменение — к {e(prev)}</i>")

        budget = [k for k in p.kpis if k is not money_k]
        if any(k["label"] == "Бюджет" for k in budget):
            out += ["", f"🎯 <b>Бюджета на {p.on.year} нет</b> — план-факт появится после его создания"]
        elif budget:
            out += ["", f"🎯 <b>План-факт</b> · <i>бюджет {e(p.budget)}</i>"]
            for k in budget:
                dot = "🔻" if k.get("tone") == "neg" else "▫️"
                out.append(f"{dot} {e(k['label'])}: <b>{e(_neg(k['value']))}</b>")
                if k.get("sub"):
                    out.append(f"      <i>{e(_neg_all(k['sub']))}</i>")

    out += ["", "━━━━━━━━━━━━━━━"]
    data_keys = ("check:", "gap:", "stale:", "cash:", "unalloc:", "map:", "common:", "staff:")
    groups = (("🧾 <b>Данные — проверить</b>", [x for x in signals if x.key.startswith(data_keys)]),
              ("📉 <b>Бюджет — отклонения</b>", [x for x in signals if not x.key.startswith(data_keys)]))
    for head_txt, items in groups:
        if not items:
            continue
        out += ["", f"{head_txt} · {len(items)}"]
        more = len(items) - 8                       # лимит сообщения Telegram — 4096 символов
        for s in items[:8]:
            head = e(s.title)
            if ": " in s.title:
                what, obj = s.title.split(": ", 1)
                if s.key.startswith(data_keys):
                    head = f"{e(what)}: <b>{e(_short_acc(obj))}</b>"
                else:
                    head = f"<b>{e(what)}</b>: {e(obj)}"
            link = f' · <a href="{base_url}{s.url}">открыть</a>' if base_url and s.url else ""
            out.append("")
            out.append(f"{mark.get(s.level, '•')} {head}{link}")
            if s.note:
                parts = [_short_acc(x.strip()) for x in s.note.split(";") if x.strip()]
                if len(parts) > 1:
                    out.append("<blockquote expandable>" + "\n".join(e(x) for x in parts) + "</blockquote>")
                else:
                    out.append(f"<i>{e(_neg_all(s.note))}</i>")
        if more > 0:
            out += ["", f"<i>…и ещё {more} — на рабочем столе</i>"]
    if not signals:
        out += ["", "🟢 <b>Всё в порядке</b> — превышений и проблем с данными нет"]
    if base_url:
        out += ["", f'👉 <a href="{base_url}/admin/">Открыть рабочий стол</a>']
    return "\n".join(out)
