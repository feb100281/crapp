"""Реестр капвложений: объекты (ремонт магазина, мебель, техника…), платежи по ним и амортизация."""

from __future__ import annotations

from datetime import date
from collections import defaultdict
from decimal import Decimal

from django.db import models

DEPR_CODE = "2503000"          # «Амортизация капвложений» — ниже EBITDA


class AssetCategory(models.TextChoices):
    FIT_OUT = "FIT_OUT", "Ремонт и обустройство помещений"
    FURNITURE = "FURNITURE", "Мебель и оборудование"
    IT = "IT", "Компьютерная и офисная техника"
    VEHICLE = "VEHICLE", "Транспорт"
    SIGN = "SIGN", "Вывески и наружная реклама"
    LIGHT = "LIGHT", "Освещение и электрооборудование"
    OTHER = "OTHER", "Прочее"


DEFAULT_LIFE = {
    AssetCategory.FIT_OUT: 60, AssetCategory.FURNITURE: 60, AssetCategory.IT: 36, AssetCategory.VEHICLE: 60,
    AssetCategory.SIGN: 36, AssetCategory.LIGHT: 60, AssetCategory.OTHER: 36,
}

# статья ДДС → категория (по ключевым словам названия, чтобы не зависеть от кодов)
CF_HINTS = [   # сначала узкие слова: «электрооборудование» не должно уйти в «оборудование»
    ("освещ", AssetCategory.LIGHT), ("электро", AssetCategory.LIGHT), ("светил", AssetCategory.LIGHT),
    ("вывеск", AssetCategory.SIGN), ("рекла", AssetCategory.SIGN),
    ("компьют", AssetCategory.IT), ("оргтехн", AssetCategory.IT),
    ("транспорт", AssetCategory.VEHICLE), ("автомоб", AssetCategory.VEHICLE),
    ("ремонт", AssetCategory.FIT_OUT), ("обустрой", AssetCategory.FIT_OUT), ("смр", AssetCategory.FIT_OUT),
    ("мебел", AssetCategory.FURNITURE), ("оборудован", AssetCategory.FURNITURE), ("техник", AssetCategory.IT),
]


def category_for(cf_name: str) -> str:
    low = (cf_name or "").lower()
    return next((c for key, c in CF_HINTS if key in low), AssetCategory.OTHER)


class LifeMode(models.TextChoices):
    MONTHS = "MONTHS", "Срок в месяцах"
    LEASE = "LEASE", "До конца аренды подразделения"


def _month(d: date) -> date:
    return d.replace(day=1)


def _add(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def months_between(a: date, b: date) -> int:
    """Число месяцев с a по b включительно."""
    return (b.year - a.year) * 12 + b.month - a.month + 1


class Asset(models.Model):
    name = models.CharField(max_length=200, verbose_name="Объект",
                            help_text="Например: «Ремонт шоурума РигаМолл», «Стеллажи склада»")
    department = models.ForeignKey("pl.Department", on_delete=models.PROTECT, null=True, blank=True,
                                   related_name="assets", verbose_name="Подразделение",
                                   help_text="Пусто — «Общие расходы»")
    category = models.CharField(max_length=10, choices=AssetCategory.choices, default=AssetCategory.OTHER,
                                verbose_name="Категория")
    start = models.DateField(verbose_name="Ввод в эксплуатацию",
                             help_text="С этого месяца начинается амортизация")
    life_mode = models.CharField(max_length=6, choices=LifeMode.choices, default=LifeMode.MONTHS,
                                 verbose_name="Срок")
    life_months = models.PositiveSmallIntegerField(default=60, verbose_name="Срок, мес.",
                                                   help_text="Подставляется по категории, можно поменять")
    amount = models.DecimalField(max_digits=16, decimal_places=2, default=0, verbose_name="Стоимость без НДС, ₽",
                                 help_text="Сумма платежей без НДС; можно поправить")
    amount_manual = models.BooleanField(default=False, verbose_name="Стоимость задана вручную")
    disposed_on = models.DateField(null=True, blank=True, verbose_name="Списан",
                                   help_text="Закрытие магазина, продажа: остаток спишется в этом месяце")
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Комментарий")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Капвложение"
        verbose_name_plural = "Реестр капвложений"
        ordering = ["-start", "name"]

    def __str__(self):
        return self.name

    # --- срок и график

    def term(self) -> int:
        if self.life_mode == LifeMode.LEASE and self.department_id and self.department.lease_end:
            return max(months_between(_month(self.start), _month(self.department.lease_end)), 1)
        return max(int(self.life_months or 1), 1)

    def end(self) -> date:
        return _add(_month(self.start), self.term() - 1)

    def _pieces(self) -> list[tuple[date, float]]:
        """Части стоимости по месяцу начала списания. Оплата после ввода — с месяца оплаты на остаток срока."""
        begin = _month(self.start)
        if self.pk and not self.amount_manual:
            parts = defaultdict(float)
            for d, net in self.payments.values_list("date", "net"):
                parts[max(begin, _month(d))] += float(net or 0)
            if parts:
                return sorted(parts.items())
        return [(begin, float(self.amount or 0))]

    def schedule(self) -> dict[date, float]:
        """Месяц → амортизация, ₽ (положительное число)."""
        begin, last = _month(self.start), self.end()
        stops = [x for x in (self.disposed_on, self.department.closed_on if self.department_id else None) if x]
        stop = max(_month(min(stops)), begin) if stops else None       # списание или закрытие магазина
        out: dict[date, float] = {}
        for first, total in self._pieces():
            if total <= 0:
                continue
            n = max(months_between(first, last), 1) if first <= last else 1   # после конца срока — сразу
            per, d, done = total / n, first, 0.0
            for _ in range(n):
                if stop and d >= stop:
                    out[stop] = out.get(stop, 0.0) + round(total - done, 2)   # остаток — в месяц списания
                    break
                out[d] = out.get(d, 0.0) + per
                done += per
                d = _add(d, 1)
        return dict(sorted(out.items()))

    def accumulated(self, on: date) -> float:
        return sum(v for k, v in self.schedule().items() if k <= _month(on))

    def book_value(self, on: date) -> float:
        return float(self.amount or 0) - self.accumulated(on)

    def monthly(self, on: date | None = None) -> float:
        """Сумма амортизации за месяц (по умолчанию — текущий)."""
        on = _month(on or date.today())
        sch = self.schedule()
        if on in sch:
            return sch[on]
        n = self.term()
        return float(self.amount or 0) / n if n else 0.0

    def recalc_amount(self) -> None:
        if not self.amount_manual:
            self.amount = Decimal(str(round(sum(p.net for p in self.payments.all()), 2)))


class AssetPayment(models.Model):
    """Платёж по инвестиционной статье ДДС — кандидат в объект реестра."""

    key = models.CharField(max_length=60, unique=True)
    date = models.DateField(db_index=True, verbose_name="Дата")
    cf_code = models.CharField(max_length=10, verbose_name="Статья ДДС")
    cf_name = models.CharField(max_length=200, blank=True, default="")
    cp_name = models.CharField(max_length=500, blank=True, default="", verbose_name="Контрагент")
    inn = models.CharField(max_length=12, blank=True, default="")
    text = models.TextField(blank=True, default="", verbose_name="Назначение")
    gross = models.FloatField(verbose_name="Сумма с НДС")
    net = models.FloatField(verbose_name="Без НДС")
    dept_guess = models.CharField(max_length=100, blank=True, default="", verbose_name="Подразделение по тексту")
    asset = models.ForeignKey(Asset, on_delete=models.SET_NULL, null=True, blank=True, related_name="payments",
                              verbose_name="Объект")
    ignored = models.BooleanField(default=False, verbose_name="Не капвложение")

    class Meta:
        verbose_name = "Платёж по капвложениям"
        verbose_name_plural = "Платежи по капвложениям"
        ordering = ["-date"]
