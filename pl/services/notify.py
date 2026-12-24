"""Рассылка финансового пульса: кому что уйдёт (предпросмотр) и отправка в Telegram / на почту."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from django.conf import settings

from ..models_notify import AlertSent, NotifyRecipient, NotifySend
from .pulse import Pulse, Signal, digest_text, title

GROW = 1.1                      # повторить сигнал, если он вырос на 10%


@dataclass
class Letter:
    recipient: NotifyRecipient
    signals: list[Signal] = field(default_factory=list)
    digest: bool = False
    channels: list[str] = field(default_factory=list)
    skipped: int = 0            # сигналов не повторяем — уже уходили
    problem: str = ""

    @property
    def empty(self) -> bool:
        return not self.digest and not self.signals


def _scope(r: NotifyRecipient) -> set[str]:
    return set(r.departments.values_list("name", flat=True))


def plan(p: Pulse) -> list[Letter]:
    """Кому что уйдёт. Сводка — только получателям «вся компания»."""
    out = []
    for r in NotifyRecipient.objects.filter(is_active=True).select_related("tg_user").prefetch_related("departments"):
        depts = _scope(r)
        sent = dict(AlertSent.objects.filter(recipient=r).values_list("key", "value"))
        l = Letter(r, digest=r.send_digest and not depts)
        if r.send_alerts:
            for s in p.signals:
                if s.level not in ("bad", "warn"):
                    continue
                if depts and s.dept not in depts:
                    continue
                if r.only_new and s.key in sent and abs(s.value) <= abs(sent[s.key]) * GROW:
                    l.skipped += 1
                    continue
                l.signals.append(s)
        tg = r.tg_user if r.tg_user_id else None
        if r.tg_user_id and tg is None:
            l.problem = "Telegram: человек не найден среди подключённых к боту — выберите заново"
        elif tg is not None and tg.is_active:
            l.channels.append("telegram")
        if r.email:
            l.channels.append("email")
        out.append(l)
    return out


def _telegram(chat_id: int, text: str) -> None:
    from tgbot import tunnel
    from tgbot.api import Bot
    from tgbot.conf import token

    import os

    from tgbot.api import TelegramUnreachable

    port = tunnel._local_port()
    how = "напрямую"
    if os.getenv("TELEGRAM_TUNNEL", "").strip():
        if tunnel._listening(port):
            how = f"через туннель :{port} (уже был открыт)"
        else:
            tunnel.ensure()             # туннеля нет — поднимаем SSH сами
            how = f"через туннель :{port} (поднят сейчас)"
    elif os.getenv("TELEGRAM_PROXY", "").strip():
        how = "через прокси из .env"
    try:
        Bot(token()).send(chat_id, text)
    except TelegramUnreachable as e:
        raise TelegramUnreachable(f"{e} — {how}") from None


def _email(to: str, subject: str, html: str, text: str) -> None:
    from django.core.mail import EmailMultiAlternatives

    if not settings.EMAIL_HOST_USER or not settings.EMAIL_HOST_PASSWORD:
        raise RuntimeError("почта не настроена: EMAIL_HOST_USER и EMAIL_HOST_PASSWORD в .env")
    msg = EmailMultiAlternatives(subject, text, settings.DEFAULT_FROM_EMAIL, [to])
    msg.attach_alternative(html, "text/html")
    msg.send()


def send(p: Pulse, user=None, base_url: str = "", only=None) -> NotifySend:
    """only — id получателей, выбранных на странице рассылки; None — все."""
    base = getattr(settings, "SITE_URL", "") or base_url      # без SITE_URL — адрес, с которого нажали кнопку
    log, ok, bad = [], 0, 0
    for l in plan(p):
        if l.empty or not l.channels or (only is not None and l.recipient.pk not in only):
            continue
        subject = f"{title()} · {p.on:%d.%m.%Y}" + (f" · сигналов: {len(l.signals)}" if l.signals else "")
        delivered = False
        for ch in l.channels:
            try:
                if ch == "telegram":
                    _telegram(l.recipient.tg_user.tg_id, digest_text(p, l.signals, html=False, base_url=base,
                                                                     full=l.digest))
                else:
                    _email(l.recipient.email, subject,
                           digest_text(p, l.signals, html=True, base_url=base, full=l.digest),
                           re.sub(r"<[^>]+>", "", digest_text(p, l.signals, html=False, full=l.digest)))
                ok += 1
                delivered = True
                log.append(f"✓ {l.recipient.name} · {ch}")
            except Exception as e:          # одна ошибка не останавливает остальных
                bad += 1
                log.append(f"✗ {l.recipient.name} · {ch}: {str(e)[:200]}")
        if delivered:
            for s in l.signals:
                AlertSent.objects.update_or_create(recipient=l.recipient, key=s.key, defaults={"value": s.value})
    return NotifySend.objects.create(user=user if user and user.is_authenticated else None, data_on=p.on,
                                     sent=ok, failed=bad, log="\n".join(log))
