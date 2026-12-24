"""Рассылка: получатели, предпросмотр и отправка, история."""

from __future__ import annotations

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from core.admins.base_admin import AppModelAdmin

from ..models_notify import NotifyRecipient, NotifySend


@admin.register(NotifyRecipient)
class NotifyRecipientAdmin(AppModelAdmin):
    list_display = ("name", "channels_display", "scope_display", "send_digest", "send_alerts", "is_active")
    list_editable = ("send_digest", "send_alerts", "is_active")
    filter_horizontal = ("departments",)
    actions_list = ["preview_link"]
    fieldsets = (
        (None, {"fields": ("name", "is_active")}),
        ("Куда", {"fields": ("tg_user", "email")}),
        ("Что", {"fields": ("departments", ("send_digest", "send_alerts"), "only_new")}),
    )

    def get_urls(self):
        v = self.admin_site.admin_view
        return [path("pulse/", v(self.pulse_view), name="pl_pulse_send"),
                path("pulse/letter/", v(self.letter_view), name="pl_pulse_preview"), *super().get_urls()]

    def letter_view(self, request):
        from django.conf import settings
        from django.http import HttpResponse

        from ..services import pulse

        if not self.has_view_permission(request):
            raise PermissionDenied
        p = pulse.build(request.user)
        return HttpResponse(pulse.digest_text(p, [s for s in p.signals if s.level in ("bad", "warn")], html=True,
                                              base_url=getattr(settings, "SITE_URL", "")))

    @action(description="Предпросмотр и отправка", url_path="preview-link", icon="send", variant=ActionVariant.PRIMARY)
    def preview_link(self, request):
        return redirect(reverse("admin:pl_pulse_send"))

    @display(description="Куда")
    def channels_display(self, obj):
        out = []
        if obj.tg_user_id:
            out.append(f"Telegram · {obj.tg_user.first_name or obj.tg_user.username or obj.tg_user.tg_id}")
        if obj.email:
            out.append(obj.email)
        return " · ".join(out) or "—"

    @display(description="Что получает")
    def scope_display(self, obj):
        names = list(obj.departments.values_list("name", flat=True))
        return ", ".join(names) if names else "вся компания"

    def pulse_view(self, request):
        from ..services import notify, pulse

        if not self.has_view_permission(request):
            raise PermissionDenied
        p = pulse.build(request.user)
        if request.method == "POST":
            if not self.has_change_permission(request):
                raise PermissionDenied
            only = {int(x) for x in request.POST.getlist("to") if x.isdigit()}
            if not only:
                messages.warning(request, "Не выбран ни один получатель")
                return redirect(reverse("admin:pl_pulse_send"))
            s = notify.send(p, request.user, request.build_absolute_uri("/").rstrip("/"), only=only)
            if s.failed:
                messages.warning(request, f"Отправлено: {s.sent}, ошибок: {s.failed}. Подробности — в истории рассылки.")
            elif s.sent:
                messages.success(request, f"Сводка отправлена: {s.sent}")
            else:
                messages.info(request, "Отправлять нечего: новых сигналов нет, а сводку никто не получает")
            return redirect(request.POST.get("next") or reverse("admin:index"))
        letters = notify.plan(p)
        last = NotifySend.objects.first()
        return TemplateResponse(request, "pl/pulse_send.html", {
            **self.admin_site.each_context(request), "title": "Рассылка", "opts": self.model._meta,
            "p": p, "letters": letters, "last": last, "pulse_title": pulse.title(),
            "recipients_url": reverse("admin:pl_notifyrecipient_changelist"),
            "add_url": reverse("admin:pl_notifyrecipient_add"),
            "history_url": reverse("admin:pl_notifysend_changelist"),
        })


@admin.register(NotifySend)
class NotifySendAdmin(AppModelAdmin):
    list_display = ("at", "user", "data_on", "sent", "failed")
    readonly_fields = ("at", "user", "data_on", "sent", "failed", "log")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
