"""Рассылка финансового пульса: получатели, журнал отправок, отправленные сигналы."""

from django.conf import settings
from django.db import models


class NotifyRecipient(models.Model):
    name = models.CharField(max_length=150, verbose_name="Кто")
    tg_user = models.ForeignKey("tgbot.TgUser", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                verbose_name="Telegram", help_text="Человек, подключённый к боту")
    email = models.EmailField(blank=True, default="", verbose_name="Почта")
    departments = models.ManyToManyField("pl.Department", blank=True, related_name="+", verbose_name="Подразделения",
                                         help_text="Пусто — вся компания: сводка и все сигналы. "
                                                   "Выбраны — только сигналы этих подразделений")
    send_digest = models.BooleanField(default=True, verbose_name="Сводка: деньги, выручка, EBITDA")
    send_alerts = models.BooleanField(default=True, verbose_name="Сигналы план-факта")
    only_new = models.BooleanField(default=True, verbose_name="Только новые сигналы",
                                   help_text="Не повторять сигнал, который уже уходил, если он не вырос")
    is_active = models.BooleanField(default=True, verbose_name="Получает")

    class Meta:
        verbose_name = "Получатель рассылки"
        verbose_name_plural = "Рассылка: получатели"
        ordering = ["name"]

    def __str__(self):
        return self.name


class NotifySend(models.Model):
    at = models.DateTimeField(auto_now_add=True, verbose_name="Когда")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+",
                             verbose_name="Кто отправил")
    data_on = models.DateField(null=True, verbose_name="Данные на")
    sent = models.PositiveIntegerField(default=0, verbose_name="Доставлено")
    failed = models.PositiveIntegerField(default=0, verbose_name="Ошибок")
    log = models.TextField(blank=True, default="", verbose_name="Журнал")

    class Meta:
        verbose_name = "Отправка рассылки"
        verbose_name_plural = "Рассылка: история"
        ordering = ["-at"]


class AlertSent(models.Model):
    """Какой сигнал и с каким значением уже уходил — чтобы не повторять."""

    recipient = models.ForeignKey(NotifyRecipient, on_delete=models.CASCADE, related_name="alerts")
    key = models.CharField(max_length=200)
    value = models.FloatField(default=0)
    at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("recipient", "key")]
