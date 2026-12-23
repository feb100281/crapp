"""Капвложения: реестр объектов, новые платежи (разбор в объекты), окупаемость магазинов."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied

from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from core.admins.base_admin import AppModelAdmin
from dashboard.admin.common import money, money_cell

from ..models import Asset, AssetCategory, AssetPayment, Department, LifeMode
from ..models_capex import DEFAULT_LIFE, category_for
from ..services.budget import MONTHS
from ..services.seed import COMMON
from .refs_admin import RebuildMixin

def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


MONTHS_FULL = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь",
               "ноябрь", "декабрь"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
              "ноября", "декабря"]


YEARS_LABEL = {12: "1 год", 24: "2 года", 36: "3 года", 48: "4 года", 60: "5 лет", 84: "7 лет", 120: "10 лет"}


def _term_text(a: Asset) -> str:
    n = a.term()
    base = YEARS_LABEL.get(n, f"{n} мес.")
    if a.life_mode == LifeMode.LEASE:
        return f"{base} · до конца аренды" if a.department_id and a.department.lease_end else \
            f"{base} · аренда не указана"
    return base


class AssetForm(forms.ModelForm):
    class Meta:
        model = Asset
        fields = ["name", "department", "category", "start", "life_mode", "life_months", "amount", "amount_manual",
                  "disposed_on", "note"]


class PaymentInline(admin.TabularInline):
    model = AssetPayment
    extra = 0
    fields = ("date", "cp_name", "text_short", "gross", "net", "cf_name")
    readonly_fields = fields
    can_delete = False
    verbose_name_plural = "Платежи"

    def has_add_permission(self, request, obj=None):
        return False

    @display(description="Назначение")
    def text_short(self, obj):
        return (obj.text or "")[:120]


def _asset_state(obj) -> str:
    today = date.today().replace(day=1)
    closed = obj.department.closed_on if obj.department_id else None
    if obj.disposed_on and obj.disposed_on.replace(day=1) <= today:
        return "списан"
    if closed and closed.replace(day=1) <= today and obj.start <= closed:
        return "магазин закрыт"
    if obj.start > today:
        return "ещё не введён"
    return "самортизирован" if obj.end() < today else "амортизируется"


class AssetStateFilter(admin.SimpleListFilter):
    title = "Статус"
    parameter_name = "state"
    CHOICES = (("амортизируется", "Амортизируется"), ("ещё не введён", "Ещё не введён"),
               ("самортизирован", "Самортизирован"), ("магазин закрыт", "Магазин закрыт"), ("списан", "Списан"))

    def lookups(self, request, model_admin):
        return self.CHOICES

    def queryset(self, request, queryset):
        if not self.value():
            return queryset
        ids = [a.pk for a in queryset.select_related("department") if _asset_state(a) == self.value()]
        return queryset.filter(pk__in=ids)


def _asset_groups() -> list[tuple[str, list]]:
    """Объекты реестра по подразделениям — для «Добавить к объекту»."""
    out: dict[str, list] = {}
    for a in Asset.objects.select_related("department").order_by("department__sort", "department__name", "-start"):
        a.label = f"{a.name} · с {a.start:%m.%Y} · {money(a.amount)} ₽"
        out.setdefault(a.department.name if a.department_id else "Общие расходы", []).append(a)
    return list(out.items())


@admin.register(Asset)
class AssetAdmin(RebuildMixin, AppModelAdmin):
    form = AssetForm
    inlines = [PaymentInline]
    list_display = ("name", "department", "category", "start_display", "term_display", "amount_display",
                    "monthly_display", "book_display", "state_display")
    list_filter = (AssetStateFilter, "category", "department", "life_mode")
    list_before_template = "pl/capex/registry_bar.html"
    actions = ["merge_assets"]

    @admin.action(description="Объединить отмеченные в один объект")
    def merge_assets(self, request, queryset):
        items = list(queryset.select_related("department"))
        if len(items) < 2:
            messages.warning(request, "Отметьте хотя бы два объекта")
            return
        if len({a.department_id for a in items}) > 1:
            messages.warning(request, "Объединять можно только объекты одного подразделения")
            return
        # остаётся самый крупный: его название, срок и дата ввода
        target = max(items, key=lambda a: float(a.amount or 0))
        others = [a for a in items if a.pk != target.pk]
        moved = AssetPayment.objects.filter(asset__in=others).update(asset=target)
        manual = sum(float(a.amount or 0) for a in others if a.amount_manual)
        if target.amount_manual or manual:
            target.amount = Decimal(str(round(float(target.amount or 0) + sum(float(a.amount or 0) for a in others), 2)))
            target.amount_manual = True
        else:
            target.recalc_amount()
        notes = [target.note] + [f"объединён с «{a.name}» (ввод {a.start:%m.%Y})" for a in others]
        target.note = "; ".join(n for n in notes if n)[:300]
        target.save()
        for a in others:
            a.delete()
        messages.success(request, format_html(
            "Объединено в «{}»: платежей перенесено {}, стоимость {} ₽, ввод {}. Проверьте дату ввода и срок, "
            "затем нажмите «Пересчитать P&amp;L».", target.name, moved, money(target.amount), f"{target.start:%m.%Y}"))
    list_filter_sheet = True                # фильтры — в панели сверху, боковую не показываем

    def changelist_view(self, request, extra_context=None):
        resp = super().changelist_view(request, extra_context)
        cl = getattr(resp, "context_data", {}).get("cl") if hasattr(resp, "context_data") else None
        if cl is not None:
            qs = list(cl.queryset.select_related("department"))
            today = date.today()
            resp.context_data.update({
                "reg_depts": Department.objects.filter(assets__isnull=False).distinct().order_by("sort", "name"),
                "reg_cats": AssetCategory.choices,
                "reg_states": AssetStateFilter.CHOICES,
                "reg_n": len(qs),
                "reg_cost": money(sum(float(a.amount or 0) for a in qs)),
                "reg_book": money(sum(a.book_value(today) for a in qs)),
                "reg_month": money(sum(a.schedule().get(today.replace(day=1), 0.0) for a in qs)),
            })
        return resp
    search_fields = ("name", "note", "payments__cp_name")
    actions_list = ["inbox_link", "statement_link", "payback_link", "rebuild_pl"]
    fieldsets = (
        (None, {"fields": ("name", ("department", "category"), "note")}),
        ("Амортизация", {"fields": (("start", "life_mode", "life_months"), ("amount", "amount_manual"),
                                    "disposed_on", "schedule_display")}),
    )
    readonly_fields = ("schedule_display",)

    def get_urls(self):
        v = self.admin_site.admin_view
        return [path("inbox/", v(self.inbox_view), name="pl_asset_inbox"),
                path("payback/", v(self.payback_view), name="pl_asset_payback"),
                path("statement/", v(self.statement_view), name="pl_asset_statement"),
                path("payback/<str:dept>/", v(self.dept_view), name="pl_asset_dept"), *super().get_urls()]

    @action(description="Разбор платежей", url_path="inbox-link", icon="inbox", variant=ActionVariant.PRIMARY)
    def inbox_link(self, request):
        return redirect(reverse("admin:pl_asset_inbox"))

    @action(description="Ведомость амортизации", url_path="statement-link", icon="receipt_long")
    def statement_link(self, request):
        return redirect(reverse("admin:pl_asset_statement"))

    @action(description="Окупаемость магазинов", url_path="payback-link", icon="savings")
    def payback_link(self, request):
        return redirect(reverse("admin:pl_asset_payback"))

    @display(description="Ввод", ordering="start")
    def start_display(self, obj):
        return f"{MONTHS[obj.start.month - 1]} {obj.start.year}"

    @display(description="Срок")
    def term_display(self, obj):
        return _term_text(obj)

    @display(description="Стоимость, ₽", ordering="amount")
    def amount_display(self, obj):
        return money_cell(obj.amount)

    @display(description="В месяц, ₽")
    def monthly_display(self, obj):
        return money_cell(obj.monthly())

    @display(description="Остаток, ₽")
    def book_display(self, obj):
        return money_cell(obj.book_value(date.today()))

    @display(description="Статус", label={"амортизируется": "info", "самортизирован": "success", "списан": "gray",
                                          "магазин закрыт": "danger", "ещё не введён": "warning"})
    def state_display(self, obj):
        return _asset_state(obj)

    @display(description="График по годам")
    def schedule_display(self, obj):
        if not obj or not obj.pk:
            return "Появится после сохранения"
        by_year = defaultdict(float)
        for p, v in obj.schedule().items():
            by_year[p.year] += v
        if not by_year:
            return "—"
        cells = mark_safe("".join(f"<span><i>{y}</i><b>{money(v)}</b></span>" for y, v in sorted(by_year.items())))
        return format_html('<div class="pk-cx-sched">{}</div><div class="pk-bd-muted">с {} по {} · {} ₽ в месяц</div>',
                           cells, f"{MONTHS[obj.start.month - 1]} {obj.start.year}",
                           f"{MONTHS[obj.end().month - 1]} {obj.end().year}", money(obj.monthly()))

    def get_changeform_initial_data(self, request):
        return {"start": date.today().replace(day=1)}

    def save_model(self, request, obj, form, change):
        if "category" in form.changed_data and "life_months" not in form.changed_data:
            obj.life_months = DEFAULT_LIFE.get(obj.category, obj.life_months)
        super().save_model(request, obj, form, change)
        obj.recalc_amount()
        obj.save(update_fields=["amount"])
        messages.info(request, "Чтобы изменения попали в P&L, нажмите «Пересчитать P&L» в реестре")

    # --- новые платежи

    def inbox_view(self, request):
        from ..services import capex

        if not self.has_view_permission(request):
            raise PermissionDenied
        if request.method == "POST":
            if not self.has_change_permission(request):
                raise PermissionDenied
            return self._inbox_post(request)
        st = capex.sync_payments()
        if request.GET.get("export") == "xlsx":
            from core.reports.http import xlsx_response

            return xlsx_response(capex.inbox_book(), "Разбор капвложений")
        if st["new"]:
            messages.info(request, f"Из ДДС подтянуто новых платежей: {st['new']}")
        if st["assets"]:                          # перенос на другую статью затронул объекты — нужен пересчёт P&L
            messages.warning(request, "Платежи перенесены в ДДС на другие статьи, стоимость объектов пересчитана: "
                             + ", ".join(st["assets"][:5]) + " — нажмите «Пересчитать P&L»")
        groups = capex.suggestions()
        small_limit, small = self._small_payments()
        small_ids = {x.pk for x in small}
        for g in groups:
            for x in g["items"]:
                x.small = x.pk in small_ids
                x.src_url = (reverse("admin:treasury_bsline_change", args=[int(x.key[2:])])
                             if x.key.startswith("B:") and x.key[2:].isdigit() else "")
            g["has_small"] = any(x.small for x in g["items"])
        existing = {}                            # подразделение × категория → последний объект
        for a in Asset.objects.select_related("department").order_by("start"):
            existing[(a.department.name if a.department_id else "", a.category)] = a
        for g in groups:
            g["cat"] = category_for(g["cf_name"])
            g["match"] = existing.get((g["dept"] or "", g["cat"]))
            g["life"] = DEFAULT_LIFE.get(g["cat"], 36)
            g["start"] = g["last"].replace(day=1)
            g["name"] = f"{g['cf_name']}" + (f" · {g['dept']}" if g["dept"] else "")
            g["net_v"], g["gross_v"] = money(g["net"]), money(g["gross"])
            for p in g["items"]:
                p.gross_v = money(p.gross)
            g["q"] = " ".join([g["cp"] or "", g["cf_name"] or "", g["dept"] or ""] +
                              [p.text or "" for p in g["items"]]).lower()
        return TemplateResponse(request, "pl/capex/inbox.html", {
            **self.admin_site.each_context(request), "title": "Капвложения: разбор платежей", "opts": self.model._meta,
            "groups": groups, "categories": AssetCategory.choices,
            "life_of": __import__("json").dumps({str(k): v for k, v in DEFAULT_LIFE.items()}),
            "depts": list(Department.objects.exclude(name=COMMON).order_by("sort", "name").values_list("name", flat=True)),
            "asset_groups": _asset_groups(),
            "f_depts": sorted({g["dept"] for g in groups if g["dept"]}),
            "f_cfs": sorted({g["cf_name"] for g in groups if g["cf_name"]}),
            "registry_url": reverse("admin:pl_asset_changelist"),
            "rebuild_url": reverse("admin:pl_asset_rebuild_pl"),
            "ignored": AssetPayment.objects.filter(ignored=True).count(),
            "small_limit": money(small_limit) if small_limit else "",

            "total": money(sum(g["net"] for g in groups)),
        })

    def _small_payments(self):
        from ..models import PLSettings

        limit = float(PLSettings.get().capex_small_limit or 0)
        if limit <= 0:
            return limit, []
        return limit, list(AssetPayment.objects.filter(asset__isnull=True, ignored=False, net__lt=limit, net__gt=0))

    def _write_off_small(self, request, pays):
        """Отмеченные платежи — сразу в P&L: объект «Мелкое оборудование» на подразделение и год, срок 1 месяц."""
        from ..models import PLSettings

        limit = float(PLSettings.get().capex_small_limit or 0)
        depts = {d.name: d for d in Department.objects.all()}
        buckets = defaultdict(list)
        for x in pays:                          # один объект на подразделение и год
            buckets[(x.dept_guess or "", x.date.year)].append(x)
        made = 0
        for (dept, year), items in buckets.items():
            d = depts.get(dept)
            # срок 1 месяц: каждая оплата списывается в месяце оплаты
            a, created = Asset.objects.get_or_create(
                name=f"Мелкое оборудование · {dept or 'Общие расходы'} · {year}"[:200], department=d,
                defaults={"category": AssetCategory.OTHER, "start": date(year, 1, 1), "life_mode": LifeMode.MONTHS,
                          "life_months": 1, "note": "мелкие покупки — в P&L в месяце оплаты"})
            made += created
            AssetPayment.objects.filter(pk__in=[x.pk for x in items]).update(asset=a)
            a.recalc_amount()
            a.save(update_fields=["amount"])
        messages.success(request, format_html(
            "Списано сразу: {} платежей на {} ₽ без НДС, новых объектов «Мелкое оборудование»: {}. Нажмите «Пересчитать P&amp;L».",
            len(pays), money(sum(x.net for x in pays)), made))
        return redirect(reverse("admin:pl_asset_inbox"))

    def _inbox_post(self, request):
        p = request.POST
        if p.get("what") == "rebuild_cf":
            from treasury.services.cash_reports import build as build_cash_reports

            st = build_cash_reports(log=lambda *_: None)
            if st.get("skipped"):
                messages.warning(request, "ДДС не пересчитан: нет курсов ЦБ")
            else:
                messages.success(request, "ДДС пересчитан — список обновлён")
            return redirect(reverse("admin:pl_asset_inbox"))
        ids = [int(x) for x in p.getlist("ids") for x in x.split(",") if x.strip().isdigit()]
        pays = AssetPayment.objects.filter(pk__in=ids, asset__isnull=True)
        if not pays.exists():
            messages.warning(request, "Отметьте платежи")
            return redirect(reverse("admin:pl_asset_inbox"))
        what = p.get("what")
        if what == "small":
            return self._write_off_small(request, list(pays))
        if what == "ignore":
            n = pays.update(ignored=True)
            messages.info(request, f"Отмечено «не капвложение»: {n}")
        elif what == "attach":
            a = Asset.objects.filter(pk=p.get("asset") or 0).first()
            if not a:
                messages.warning(request, "Выберите объект")
                return redirect(reverse("admin:pl_asset_inbox"))
            n = pays.update(asset=a)
            a.recalc_amount()
            a.save(update_fields=["amount"])
            messages.success(request, f"Добавлено к «{a}»: {n} платежей · стоимость {money(a.amount)} ₽")
        else:
            cat = p.get("category") or category_for(pays.first().cf_name)
            try:
                start = date.fromisoformat((p.get("start") or "") + "-01") if len(p.get("start") or "") == 7 \
                    else max(x.date for x in pays).replace(day=1)
            except ValueError:
                start = max(x.date for x in pays).replace(day=1)
            dept = Department.objects.filter(name=p.get("dept") or "").first()
            mode = LifeMode.LEASE if p.get("lease") else LifeMode.MONTHS
            try:
                life = int(p.get("life") or DEFAULT_LIFE.get(cat, 36))
            except ValueError:
                life = DEFAULT_LIFE.get(cat, 36)
            a = Asset.objects.create(name=(p.get("name") or "Капвложение")[:200], department=dept, category=cat,
                                     start=start, life_mode=mode, life_months=max(life, 1))
            pays.update(asset=a)
            a.recalc_amount()
            a.save(update_fields=["amount"])
            messages.success(request, format_html(
                'Создан объект <a href="{}">{}</a>: {} ₽, {} ₽ в месяц. Когда соберёте все объекты — нажмите '
                '«Пересчитать P&amp;L» вверху', reverse("admin:pl_asset_change", args=[a.pk]), a.name, money(a.amount),
                money(a.monthly())))
        return redirect(reverse("admin:pl_asset_inbox"))

    # --- окупаемость

    def payback_view(self, request):
        from ..services import capex

        if not self.has_view_permission(request):
            raise PermissionDenied
        alloc = request.GET.get("alloc") != "0"
        rows = capex.payback(alloc=alloc)
        today = date.today().replace(day=1)

        def mname(d):
            return f"{MONTHS_FULL[d.month - 1]} {d.year}"

        for r in rows:
            pts = r["cum"]
            if pts:
                lo = min(min(c for _, c in pts), 0.0)
                hi = max(max(c for _, c in pts), r["invested"]) or 1
                span = (hi - lo) or 1
                w = 100 / max(len(pts) - 1, 1)
                r["path"] = " ".join(f"{i * w:.2f},{40 - (c - lo) / span * 40:.2f}" for i, (_, c) in enumerate(pts))
                r["inv_y"] = f"{40 - (r['invested'] - lo) / span * 40:.2f}"
                r["zero_y"] = f"{40 - (0 - lo) / span * 40:.2f}"
            _verdict(r, today)
        for r in rows:
            r["url"] = reverse("admin:pl_asset_dept", args=[r["dept"]]) + ("" if alloc else "?alloc=0")
        services = capex.service_cards()
        for c in services:
            c.update({"invested_v": money(c["invested"]), "monthly_v": money(c["monthly"]), "left_v": money(c["left"]),
                      "url": reverse("admin:pl_asset_dept", args=[c["dept"]])})
        return TemplateResponse(request, "pl/capex/payback.html", {
            **self.admin_site.each_context(request), "title": "Окупаемость магазинов", "opts": self.model._meta,
            "rows": rows, "services": services, "registry_url": reverse("admin:pl_asset_changelist"),
            "inbox_url": reverse("admin:pl_asset_inbox"), "alloc": alloc,
        })

    def dept_view(self, request, dept):
        from ..services import capex

        if not self.has_view_permission(request):
            raise PermissionDenied
        d = Department.objects.filter(name=dept).first()
        if d is None:
            return redirect(reverse("admin:pl_asset_payback"))
        alloc = request.GET.get("alloc") != "0"
        card = capex.dept_card(dept, alloc)
        rows = card["rows"]
        if request.GET.get("export") == "xlsx":
            from core.reports.http import xlsx_response

            return xlsx_response(_dept_book(d, card, alloc), f"{dept} — помесячно")
        tot = defaultdict(float)
        for r in rows:
            for k in ("rev", "gross", "own_cost", "alloc", "ebitda", "depr", "after"):
                tot[k] += r[k]
            r["label"] = f"{MONTHS[r['p'].month - 1]} {r['p'].year}"
            r["v"] = {k: money(r[k]) if round(r[k]) else "" for k in
                      ("rev", "gross", "own_cost", "alloc", "ebitda", "cum", "depr", "after")}
        assets = [{"a": a, "cost": money(a.amount), "monthly": money(a.monthly()), "term": _term_text(a),
                   "left": money(a.book_value(date.today())), "start": f"{MONTHS[a.start.month - 1]} {a.start.year}",
                   "url": reverse("admin:pl_asset_change", args=[a.pk])} for a in card["assets"]]
        service = bool(d.alloc_out)
        pay = next((r for r in capex.payback(alloc=alloc) if r["dept"] == dept), None)
        if pay:
            _verdict(pay, date.today().replace(day=1))
        return TemplateResponse(request, "pl/capex/dept.html", {
            **self.admin_site.each_context(request), "title": dept, "opts": self.model._meta, "d": d,
            "rows": rows, "tot": {k: money(v) for k, v in tot.items()}, "tot_raw": tot, "assets": assets,
            "alloc": alloc, "service": service, "pay": pay,
            "invested": money(sum(float(x["a"].amount or 0) for x in assets)),
            "back_url": reverse("admin:pl_asset_payback") + ("" if alloc else "?alloc=0"),
            "pl_url": reverse("admin:pl_plline_changelist") + f"?dept={dept}&mode=m",
        })


    # --- ведомость амортизации

    def statement_view(self, request):
        from ..services import capex

        if not self.has_view_permission(request):
            raise PermissionDenied
        today = date.today().replace(day=1)

        def month(name, default):
            raw = request.GET.get(name) or ""
            try:
                return date.fromisoformat(raw + "-01") if len(raw) == 7 else default
            except ValueError:
                return default

        d1 = month("from", today)
        d2 = max(month("to", d1), d1)
        dept = request.GET.get("dept", "")
        st = capex.statement(d1, d2, dept)
        per = (f"{MONTHS[d1.month - 1]} {d1.year}" if d1 == d2 else
               f"{MONTHS[d1.month - 1]} {d1.year} – {MONTHS[d2.month - 1]} {d2.year}")
        title = per + (f" · {dept}" if dept else " · все подразделения")
        if request.GET.get("export") == "xlsx":
            from core.reports.http import xlsx_response

            return xlsx_response(capex.statement_book(st, title), f"Амортизация {per}")
        for g in st["groups"]:
            g["sum_v"] = {k: money(v) for k, v in g["sum"].items()}
            for r in g["rows"]:
                a = r["a"]
                r.update({"cost_v": money(r["cost"]), "before_v": money(r["before"]), "period_v": money(r["period"]),
                          "acc_v": money(r["acc"]), "left_v": money(r["left"]),
                          "start_v": f"{MONTHS[a.start.month - 1]} {a.start.year}", "term": _term_text(a),
                          "url": reverse("admin:pl_asset_change", args=[a.pk])})
        used = sorted({a.department.name for a in Asset.objects.select_related("department") if a.department_id})
        from urllib.parse import urlencode

        q = urlencode({k: v for k, v in (("from", f"{d1:%Y-%m}"), ("to", f"{d2:%Y-%m}"), ("dept", dept)) if v})
        return TemplateResponse(request, "pl/capex/statement.html", {
            **self.admin_site.each_context(request), "title": "Ведомость амортизации", "opts": self.model._meta,
            "st": st, "total_v": {k: money(v) for k, v in st["total"].items()}, "title_text": title,
            "d1": f"{d1:%Y-%m}", "d2": f"{d2:%Y-%m}", "dept": dept, "depts": used, "query": q,
            "registry_url": reverse("admin:pl_asset_changelist"),
        })


def _dept_book(d, card: dict, alloc: bool):
    from core.reports.xlsx import Book, Col, Row

    book = Book(d.name, subtitle="помесячно с первого месяца продаж",
                params="₽ без НДС · " + ("с долей общих расходов" if alloc else "без общих расходов"))
    rows = [Row([f"{MONTHS[r['p'].month - 1]} {r['p'].year}", r["rev"], r["gross"], r["own_cost"], r["alloc"],
                 r["ebitda"], r["cum"], r["depr"], r["after"]]) for r in card["rows"]]
    book.sheet("Помесячно", d.name, description="EBITDA — прибыль до амортизации").table(
        [Col("Месяц", width=12), Col("Выручка", kind="money", width=14, total=True),
         Col("Валовая прибыль", kind="money", width=14, total=True),
         Col("Расходы подразделения", kind="money", width=15, total=True),
         Col("Доля общих расходов", kind="money", width=15, total=True),
         Col("EBITDA", kind="money", width=14, total=True), Col("Накопленная EBITDA", kind="money", width=15),
         Col("Амортизация", kind="money", width=13, total=True),
         Col("Прибыль после амортизации", kind="money", width=16, total=True)], rows, freeze_cols=1)
    book.sheet("Капвложения", "Капвложения подразделения").table(
        [Col("Объект", width=40), Col("Категория", width=26), Col("Ввод", kind="date", width=11),
         Col("Срок, мес.", kind="int", width=9), Col("Стоимость", kind="money", width=14, total=True),
         Col("В месяц", kind="money", width=12), Col("Остаток", kind="money", width=14, total=True)],
        [Row([a.name, a.get_category_display(), a.start, a.term(), float(a.amount or 0), a.monthly(),
              a.book_value(date.today())]) for a in card["assets"]])
    return book


def _verdict(r: dict, today: date) -> None:
    """Вывод по магазину одной фразой и подписи для карточки."""
    def mname(d):
        return f"{MONTHS_FULL[d.month - 1]} {d.year}"

    inv, earned, avg = r["invested"], r["earned"], r["avg"]
    r["invested_v"], r["earned_v"], r["avg_v"] = money(inv), money(earned), money(avg)
    r["start_v"] = f"{MONTHS_GEN[r['start'].month - 1]} {r['start'].year}" if r["start"] else "—"
    if earned >= inv:
        r["tone"], r["badge"] = "ok", "окупился"
        r["when"] = mname(r["paid_at"]) if r.get("paid_at") else "окупился"
        r["say"] = (f"Вложения окупились в {mname(r['paid_at'])}. " if r.get("paid_at") else "Вложения окупились. ") + \
            f"Сверх вложений магазин заработал {money(earned - inv)} ₽."
    elif avg > 0:
        pay = _add_months(today, r["months_left"])
        r["tone"], r["badge"] = "go", f"окупится ~ через {r['months_left']} мес."
        r["when"] = mname(pay)
        done = max(earned, 0) / inv * 100 if inv else 0
        r["say"] = (f"Магазин вернул {done:.0f}% вложений. При средней прибыли {money(avg)} ₽ в месяц "
                    f"осталось заработать {money(inv - earned)} ₽ — примерно {r['months_left']} мес., "
                    f"окупится около {MONTHS_GEN[pay.month - 1]} {pay.year}.")
    else:
        r["tone"], r["badge"] = "bad", "в убытке — не окупается"
        r["when"] = "пока нет"
        r["say"] = (f"За последние 6 месяцев магазин в среднем в минусе на {money(abs(avg))} ₽ в месяц, "
                    f"с открытия — {'убыток' if earned < 0 else 'прибыль'} {money(abs(earned))} ₽. "
                    f"Пока магазин убыточен, вложения {money(inv)} ₽ не возвращаются.")
