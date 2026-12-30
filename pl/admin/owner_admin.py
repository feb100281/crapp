"""Бюджетодержатели: справочник и план-факт по их статьям."""

from __future__ import annotations

from django.contrib import admin
from django.forms.models import BaseInlineFormSet
from django.db.models import Count
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from core.admins.base_admin import AppModelAdmin
from dashboard.admin.common import money

from ..models import BudgetOwner, Department, OwnerAccount
from ..models_budget import BudgetVersion


class OwnerAccountFormSet(BaseInlineFormSet):
    """Статья держателя по статьям — только у одного такого держателя; подразделениям можно повторять."""

    def clean(self):
        super().clean()
        if self.instance.department_id:
            return
        for form in self.forms:
            acc = form.cleaned_data.get("account") if hasattr(form, "cleaned_data") else None
            if not acc or form.cleaned_data.get("DELETE"):
                continue
            other = OwnerAccount.objects.filter(account=acc, owner__department__isnull=True) \
                .exclude(owner_id=self.instance.pk).select_related("owner").first()
            if other:
                form.add_error("account", f"Статья уже у держателя «{other.owner.name}»")


class OwnerAccountInline(admin.TabularInline):
    model = OwnerAccount
    formset = OwnerAccountFormSet
    extra = 1
    autocomplete_fields = ("account",)
    verbose_name = "Статья P&L"
    verbose_name_plural = "Статьи P&L (счёт-группа — со всеми подсчетами)"


@admin.register(BudgetOwner)
class BudgetOwnerAdmin(AppModelAdmin):
    list_display = ("name", "person", "department", "accounts_list", "report_link", "is_active")
    list_editable = ("is_active",)
    search_fields = ("name", "person", "accounts__account__name", "accounts__account__code")
    inlines = [OwnerAccountInline]
    fields = ("name", "person", "department", "note", "sort", "is_active")

    @admin.display(description="Статьи")
    def accounts_list(self, obj):
        items = [f"{oa.account.code} {oa.account.name}" for oa in obj.accounts.select_related("account")
                 .order_by("account__code")]
        return format_html("<span class='pk-mini-note'>{}</span>", "; ".join(items) or "—")

    @admin.display(description="Бюджет")
    def report_link(self, obj):
        return format_html('<a class="pk-cf-link" href="{}">ввод бюджета</a> · <a class="pk-cf-link" href="{}">план-факт</a>',
                           reverse("admin:pl_budgetowner_budget", args=[obj.pk]),
                           reverse("admin:pl_budgetowner_report", args=[obj.pk]))

    def get_urls(self):
        return [path("book/", self.admin_site.admin_view(self.book_view), name="pl_budgetowner_book"),
                path("<int:pk>/report/", self.admin_site.admin_view(self.report_view), name="pl_budgetowner_report"),
                path("<int:pk>/budget/", self.admin_site.admin_view(self.budget_view), name="pl_budgetowner_budget"),
                *super().get_urls()]

    @staticmethod
    def _version(request):
        versions = list(BudgetVersion.objects.order_by("-year", "-is_main", "name"))
        v = next((x for x in versions if str(x.pk) == (request.POST.get("v") or request.GET.get("v"))), None) or \
            next((x for x in versions if x.is_main), None) or (versions[0] if versions else None)
        return versions, v

    def budget_view(self, request, pk):
        """Ввод бюджета держателя его строками (с НДС или без); по статьям — в бюджет P&L ручными суммами."""
        from django.contrib import messages
        from django.core.exceptions import PermissionDenied
        from django.shortcuts import redirect

        from gl.models import GLAccount

        from ..models_owner import OwnerBudgetLine
        from ..services import budget as eng
        from ..services.owner_report import MONTHS

        owner = get_object_or_404(BudgetOwner, pk=pk)
        versions, v = self._version(request)
        codes = owner.codes()
        if owner.department_id:
            own = OwnerAccount.objects.filter(owner=owner).exists()
            line_codes = set(OwnerBudgetLine.objects.filter(owner=owner).values_list("account__code", flat=True))
            qs = GLAccount.objects.filter(section__gte=21, section__lte=26, children__isnull=True)
            if own:
                qs = qs.filter(code__in=set(codes) | line_codes)
            accounts = list(qs.order_by("code"))
            codes = [a.code for a in accounts]
            depts = [owner.department]
            default_dept = owner.department
        else:
            accounts = list(GLAccount.objects.filter(code__in=codes, children__isnull=True).order_by("code"))
            depts = list(Department.objects.filter(is_active=True).order_by("sort", "name"))
            default_dept = next((d for d in depts if d.name == "Общие расходы"), depts[0] if depts else None)
        from ..models_owner import OwnerApproval, OwnerStatus

        foreign = OwnerBudgetLine.objects.none()
        if owner.department_id and v is not None:
            foreign = OwnerBudgetLine.objects.filter(version=v, department=owner.department).exclude(owner=owner)
        if request.method == "POST" and v is not None and request.POST.get("status") == "pull":
            if not self.has_change_permission(request) or v.locked:
                raise PermissionDenied
            moved = list(foreign.select_related("owner"))
            start = OwnerBudgetLine.objects.filter(version=v, owner=owner).count()
            for i, ln in enumerate(moved):
                ln.note = (ln.note + " · " if ln.note else "") + f"из бюджета «{ln.owner.name}»"
                ln.owner, ln.sort = owner, start + i
            OwnerBudgetLine.objects.bulk_update(moved, ["owner", "sort", "note"])
            eng.compute(v)
            messages.success(request, f"Перенесено строк: {len(moved)} — теперь они в бюджете «{owner.name}»")
            return redirect(reverse("admin:pl_budgetowner_budget", args=[owner.pk]) + f"?v={v.pk}")

        appr = OwnerApproval.of(v, owner) if v else None
        if request.method == "POST" and v is not None and request.POST.get("status"):
            to = request.POST["status"]
            back = redirect(reverse("admin:pl_budgetowner_budget", args=[owner.pk]) + f"?v={v.pk}")
            can_approve = request.user.has_perm("pl.approve_owner_budget")
            if to == "submit" and self.has_change_permission(request) and appr.status == OwnerStatus.DRAFT:
                appr.status, appr.submitted_at = OwnerStatus.SUBMITTED, timezone.now()
                messages.success(request, f"Бюджет «{owner.name}» сдан на утверждение")
            elif to == "approve" and can_approve and appr.status != OwnerStatus.APPROVED:
                appr.status, appr.approved_at = OwnerStatus.APPROVED, timezone.now()
                appr.submitted_at = appr.submitted_at or appr.approved_at
                appr.approved_by = request.user.get_full_name() or request.user.get_username()
                messages.success(request, f"Бюджет «{owner.name}» утверждён и закрыт для правок")
            elif to == "draft" and (can_approve or (appr.status == OwnerStatus.SUBMITTED
                                                    and self.has_change_permission(request))):
                appr.status, appr.approved_at, appr.approved_by = OwnerStatus.DRAFT, None, ""
                messages.info(request, f"Бюджет «{owner.name}» снова черновик — можно менять")
            else:
                raise PermissionDenied
            appr.save()
            return back
        owner_locked = bool(appr and appr.status == OwnerStatus.APPROVED)
        if request.method == "POST" and v is not None:
            if not self.has_change_permission(request) or v.locked or owner_locked:
                raise PermissionDenied("Бюджет утверждён — верните в черновик, чтобы менять")
            acc_by = {str(a.pk): a for a in accounts}
            dep_by = {str(d.pk): d for d in depts}
            P = request.POST
            n = len(P.getlist("name"))
            new, skipped = [], 0

            def num(raw):
                raw = (raw or "").replace(" ", "").replace("\u00a0", "")
                raw = raw.replace(",", "") if "." in raw else raw.replace(",", ".")
                try:
                    return round(float(raw), 2) if raw else 0.0
                except ValueError:
                    return 0.0

            for i in range(n):
                name = P.getlist("name")[i].strip()
                acc, dep = acc_by.get(P.getlist("account")[i]), dep_by.get(P.getlist("dept")[i])
                months = [num(P.getlist(f"m{m}")[i]) for m in range(1, 13)]
                if not name and not any(months):
                    continue
                if acc is None or dep is None:
                    skipped += 1
                    continue
                new.append(OwnerBudgetLine(version=v, owner=owner, name=name or acc.name, account=acc, department=dep,
                                           with_vat=P.getlist("vat")[i] == "1",
                                           vat_free=P.getlist("vat")[i] == "none", months=months,
                                           note=P.getlist("note")[i].strip()[:300], sort=i))
            OwnerBudgetLine.objects.filter(version=v, owner=owner).delete()
            OwnerBudgetLine.objects.bulk_create(new)
            eng.compute(v)
            messages.success(request, f"Сохранено строк: {len(new)}. Бюджет P&L {v.year} пересчитан — "
                                      "суммы по статьям стоят ручными по месяцам.")
            if skipped:
                messages.warning(request, f"Не сохранено строк без статьи или подразделения: {skipped}")
            return redirect(reverse("admin:pl_budgetowner_budget", args=[owner.pk]) + f"?v={v.pk}")

        lines = list(OwnerBudgetLine.objects.filter(version=v, owner=owner).select_related("account", "department")) \
            if v else []
        rows = [{"name": l.name, "account": l.account_id, "dept": l.department_id, "note": l.note,
                 "vat": "none" if l.vat_free else ("1" if l.with_vat else "0"),
                 "months": [("" if not x else (int(x) if float(x).is_integer() else x)) for x in l.values()]}
                for l in lines]
        read_only = bool(v and v.locked) or owner_locked or not self.has_change_permission(request)
        if not read_only:
            rows.append({"name": "", "account": None, "dept": default_dept.pk if default_dept else None, "vat": "1",
                         "note": "", "months": [""] * 12})
        # что ушло в бюджет P&L: по статьям, без НДС
        to_pl = []
        if v:
            for (d, code), vals in sorted(eng.owner_cells(v).items(), key=lambda x: (x[0][1], x[0][0])):
                if (d == owner.department.name) if owner.department_id else (code in codes):
                    acc = next((a for a in accounts if a.code == code), None)
                    to_pl.append({"code": code, "name": acc.name if acc else code, "dept": d,
                                  "year": money(abs(sum(vals)))})
        used = {l.account_id for l in lines if any(l.values())}
        empty_accounts = []
        if v and not owner.department_id and len(used) < len(accounts):
            from django.db.models import Sum

            from ..models import PLLine
            from ..services.budget import window_months

            fact = dict(PLLine.objects.filter(period__in=window_months(v), account_code__in=[a.code for a in accounts])
                        .exclude(source="ALLOC").values("account_code").annotate(s=Sum("amount"))
                        .values_list("account_code", "s"))
            empty_accounts = [{"code": a.code, "name": a.name,
                               "fact": money(abs(fact.get(a.code) or 0)) if round(fact.get(a.code) or 0) else ""}
                              for a in accounts if a.pk not in used]
        pull = [{"owner": o, "n": n} for o, n in foreign.values_list("owner__name").annotate(n=Count("pk"))] \
            if owner.department_id else []
        return TemplateResponse(request, "pl/owner_budget.html", {
            "empty_accounts": empty_accounts, "pull": pull, "pull_n": sum(x["n"] for x in pull),
            **self.admin_site.each_context(request), "opts": self.model._meta, "owner": owner, "versions": versions,
            "v": v, "accounts": accounts, "depts": depts, "rows": rows, "months": MONTHS, "to_pl": to_pl,
            "locked": read_only, "v_locked": bool(v and v.locked), "appr": appr,
            "can_approve": request.user.has_perm("pl.approve_owner_budget"),
            "can_change": self.has_change_permission(request), "title": f"Бюджет «{owner.name}»: ввод",
            "report_url": reverse("admin:pl_budgetowner_report", args=[owner.pk]),
            "change_url": reverse("admin:pl_budgetowner_change", args=[owner.pk])})

    def book_view(self, request):
        """Бюджеты держателей на год: просмотр документа, PDF, Excel, статьи без плана."""
        from django.contrib import messages
        from django.core.exceptions import PermissionDenied
        from django.http import HttpResponse
        from django.shortcuts import redirect
        from urllib.parse import quote

        from core.reports.http import xlsx_response
        from dashboard.services.day_render import PdfUnavailable

        from ..models_owner import OwnerSkip
        from ..services import owner_book as book

        if not self.has_view_permission(request):
            raise PermissionDenied
        v = book.version_for(pk=request.GET.get("v") or request.POST.get("v"))
        owner = request.GET.get("owner") or None
        url = reverse("admin:pl_budgetowner_book")
        if request.method == "POST" and v is not None:
            if not self.has_change_permission(request):
                raise PermissionDenied
            acc = request.POST.get("account")
            if request.POST.get("do") == "skip" and acc:
                OwnerSkip.objects.get_or_create(account_id=acc)
                messages.success(request, "Статья отмечена: план по правилам, держатель не нужен")
            elif request.POST.get("do") == "unskip" and acc:
                OwnerSkip.objects.filter(account_id=acc).delete()
            return redirect(f"{url}?v={v.pk}" + (f"&owner={owner}" if owner else ""))
        fmt = request.GET.get("fmt")
        if v is not None and fmt == "html":
            resp = HttpResponse(book.html(v, owner))
            resp["X-Frame-Options"] = "SAMEORIGIN"
            return resp
        if v is not None and fmt in ("pdf", "xlsx"):
            sel = BudgetOwner.objects.filter(pk=owner).first() if owner else None
            name = book.file_name(v, sel)
            if fmt == "xlsx":
                from django.utils.http import content_disposition_header

                resp = xlsx_response(book.workbook(v, owner), name)
                resp["Content-Disposition"] = content_disposition_header(True, f"{name}.xlsx")
                return resp
            try:
                data = book.pdf(v, owner)
            except PdfUnavailable as exc:
                return HttpResponse(f"PDF недоступен: {exc}", status=503, content_type="text/plain; charset=utf-8")
            resp = HttpResponse(data, content_type="application/pdf")
            resp["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(name)}.pdf"
            return resp
        data = book.owners_data(v) if v else []
        appr = book.approvals(v) if v else {}
        q = f"v={v.pk}" + (f"&owner={owner}" if owner else "") if v else ""
        return TemplateResponse(request, "pl/owner_book.html", {
            **self.admin_site.each_context(request), "opts": self.model._meta, "v": v,
            "versions": BudgetVersion.objects.order_by("-year", "-is_main", "name"), "owner": owner or "",
            "owners": [{"pk": o["owner"].pk, "name": o["owner"].name, "year": money(o["year"]),
                        "status": appr[o["owner"].pk].label() if o["owner"].pk in appr else "черновик"} for o in data],
            "total": money(sum(o["year"] for o in data)), "cov": book.coverage(v) if v else None,
            "skipped": OwnerSkip.objects.select_related("account").order_by("account__code"),
            "can_change": self.has_change_permission(request), "q": q,
            "title": f"Бюджеты держателей {v.year}" if v else "Бюджеты держателей"})

    def report_view(self, request, pk):
        from core.reports.http import xlsx_response

        from ..services import owner_report as rep

        owner = get_object_or_404(BudgetOwner, pk=pk)
        versions = list(BudgetVersion.objects.order_by("-year", "-is_main", "name"))
        v = next((x for x in versions if str(x.pk) == request.GET.get("v")), None) or \
            next((x for x in versions if x.is_main), None) or (versions[0] if versions else None)
        dept = request.GET.get("dept") or None
        mode = "m" if request.GET.get("m") == "m" else "q"
        ctx = {**self.admin_site.each_context(request), "opts": self.model._meta, "owner": owner,
               "owners": BudgetOwner.objects.filter(is_active=True), "versions": versions, "v": v, "dept": dept or "",
               "mode": mode, "depts": list(Department.objects.order_by("sort", "name").values_list("name", flat=True)),
               "title": f"Бюджет «{owner.name}»: план-факт"}
        if v is None:
            return TemplateResponse(request, "pl/owner_report.html", {**ctx, "empty": "Нет ни одного бюджета"})
        if request.GET.get("export") == "xlsx":
            from django.utils.http import content_disposition_header

            resp = xlsx_response(rep.workbook(owner, v, dept, mode), rep.doc_name(owner, v, dept))
            resp["Content-Disposition"] = content_disposition_header(True, f"{rep.doc_name(owner, v, dept)}.xlsx")
            return resp
        if request.GET.get("export") == "pdf":
            from django.http import HttpResponse
            from django.utils.http import content_disposition_header

            from dashboard.services.day_render import PdfUnavailable

            try:
                data = rep.doc_pdf(owner, v, dept)
            except PdfUnavailable as exc:
                return HttpResponse(f"PDF недоступен: {exc}", status=503, content_type="text/plain; charset=utf-8")
            resp = HttpResponse(data, content_type="application/pdf")
            resp["Content-Disposition"] = content_disposition_header(True, f"{rep.doc_name(owner, v, dept)}.pdf")
            return resp
        data = rep.build(owner, v, dept)
        pers = rep.periods(mode, data["last"])

        def fmt(series):
            out = []
            for per in pers:
                c = rep.cell(series, per)
                out.append({"plan": money(c["plan"]) if round(c["plan"]) else "",
                            "fact": money(c["fact"]) if round(c["fact"]) else "",
                            "dev": (("+" if c["dev"] > 0 else "") + money(c["dev"])) if c["dev"] is not None
                            and round(c["dev"]) else "",
                            "pct": f"{c['pct']:+.0f}%" if c["pct"] is not None and round(c["dev"] or 0) else "",
                            "over": c["over"], "under": c["dev"] is not None and c["dev"] < -1,
                            "partial": c["partial"], "year": per.get("year")})
            return out

        rows = [{**r, "cells": fmt(r)} for r in data["rows"]]
        no_accounts = not owner.accounts.exists()
        return TemplateResponse(request, "pl/owner_report.html", {
            **ctx, "pers": pers, "rows": rows, "total": fmt(data["total"]), "last": data["last"],
            "last_label": rep.MONTHS[data["last"] - 1].lower() if data["last"] else "", "year": data["year"],
            "no_accounts": no_accounts, "change_url": reverse("admin:pl_budgetowner_change", args=[owner.pk])})
