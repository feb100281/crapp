"""
Бюджет: сценарии, допущения, правила строк, ручные правки, рассчитанные значения,
бюджет движения денег и календарь маркетинга.

Бюджет строится по структуре P&L (подразделение × счёт × месяц). Каждая строка — правило,
цифры считает services/budget.py; ручная правка ячейки главнее правила.
"""

from __future__ import annotations

from django.db import models

from gl.models import GLAccount
from treasury.models.cf_item_model import CFItem


class BudgetStatus(models.TextChoices):
    DRAFT = "DRAFT", "Черновик"
    APPROVED = "APPROVED", "Утверждён"
    ARCHIVE = "ARCHIVE", "Архив"


MONTH_CHOICES = [(i, n) for i, n in enumerate(
    ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь",
     "декабрь"], start=1)]


class BudgetVersion(models.Model):
    """Сценарий бюджета на год: допущения («ручки») + правила строк."""

    year = models.PositiveSmallIntegerField(verbose_name="Год бюджета")
    name = models.CharField(max_length=100, default="Базовый", verbose_name="Сценарий")
    status = models.CharField(max_length=10, choices=BudgetStatus.choices, default=BudgetStatus.DRAFT,
                              verbose_name="Статус")
    is_main = models.BooleanField(default=False, verbose_name="Основной (для план-факта)",
                                  help_text="С ним сравнивается факт в P&L; один на год")
    base_from = models.DateField(verbose_name="База: с месяца",
                                 help_text="Факт, от которого считаются правила (обычно последние 12 полных месяцев)")
    base_to = models.DateField(verbose_name="База: по месяц")

    revenue_growth = models.DecimalField(max_digits=6, decimal_places=2, default=10,
                                         verbose_name="Рост выручки, %", help_text="К тому же месяцу базы")
    cost_inflation = models.DecimalField(max_digits=6, decimal_places=2, default=8,
                                         verbose_name="Рост прочих расходов, %")
    rent_index = models.DecimalField(max_digits=6, decimal_places=2, default=0, verbose_name="Индексация аренды, %")
    rent_index_month = models.PositiveSmallIntegerField(choices=MONTH_CHOICES, default=1,
                                                        verbose_name="Аренда растёт с")
    payroll_index = models.DecimalField(max_digits=6, decimal_places=2, default=0,
                                        verbose_name="Индексация ФОТ, %")
    payroll_index_month = models.PositiveSmallIntegerField(choices=MONTH_CHOICES, default=1,
                                                           verbose_name="ФОТ растёт с")
    contrib_rate = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True,
                                       verbose_name="Взносы, % от ФОТ", help_text="Пусто — как в базе")
    dev_pct = models.DecimalField(max_digits=6, decimal_places=2, default=5,
                                  verbose_name="Подсветка отклонений от, %")
    dev_abs = models.DecimalField(max_digits=14, decimal_places=2, default=30000,
                                  verbose_name="и не меньше, ₽")
    cash_opening = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True,
                                       verbose_name="Деньги на начало года, ₽",
                                       help_text="Пусто — остаток на счетах и в кассе по последним данным")
    note = models.TextField(blank=True, default="", verbose_name="Комментарий")
    created_at = models.DateTimeField(auto_now_add=True)
    computed_at = models.DateTimeField(null=True, blank=True, verbose_name="Пересчитан")
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name="Утверждён")

    class Meta:
        verbose_name = "Бюджет"
        verbose_name_plural = "Бюджеты"
        ordering = ["-year", "-is_main", "name"]

    def __str__(self) -> str:
        return f"{self.year} · {self.name}"

    @property
    def locked(self) -> bool:
        return self.status != BudgetStatus.DRAFT


class BudgetMethod(models.TextChoices):
    LY = "LY", "Как в базе по месяцам ± %"
    AVG = "AVG", "Среднее за базу ± %"
    PCT_REV = "PCT_REV", "% от выручки подразделения"
    PCT_COGS = "PCT_COGS", "% от себестоимости товаров"
    PCT_ACC = "PCT_ACC", "% от другой статьи"
    FIXED = "FIXED", "Фикс в месяц + индексация"
    ANNUAL = "ANNUAL", "Сумма на год по сезонности"
    NEW = "NEW", "Новый магазин: площадь × выручка на м²"
    MKT = "MKT", "Календарь маркетинга + постоянная часть"
    DEPR = "DEPR", "Амортизация по реестру капвложений"
    MANUAL = "MANUAL", "Вручную по месяцам"
    ZERO = "ZERO", "Не планировать"


class BudgetLine(models.Model):
    """Правило строки: подразделение × счёт P&L. Пустые параметры — «по базе» или из допущений сценария."""

    version = models.ForeignKey(BudgetVersion, on_delete=models.CASCADE, related_name="lines")
    department = models.ForeignKey("pl.Department", on_delete=models.CASCADE, related_name="+",
                                   verbose_name="Подразделение")
    account = models.ForeignKey(GLAccount, on_delete=models.CASCADE, related_name="+", verbose_name="Счёт P&L")
    method = models.CharField(max_length=10, choices=BudgetMethod.choices, verbose_name="Правило")
    pct = models.DecimalField(max_digits=8, decimal_places=3, null=True, blank=True, verbose_name="Процент")
    amount = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True, verbose_name="Сумма, ₽")
    from_month = models.PositiveSmallIntegerField(choices=MONTH_CHOICES, null=True, blank=True,
                                                  verbose_name="С месяца")
    ref_account = models.ForeignKey(GLAccount, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                    verbose_name="От статьи")
    area = models.DecimalField(max_digits=9, decimal_places=1, null=True, blank=True, verbose_name="Площадь, м²")
    ramp = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name="Выход на полную выручку, мес.")
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Комментарий")
    summary = models.CharField(max_length=300, blank=True, default="", verbose_name="Как считается",
                               help_text="Заполняется при пересчёте: правило с подставленными значениями")
    chip = models.CharField(max_length=60, blank=True, default="")

    class Meta:
        verbose_name = "Правило бюджета"
        verbose_name_plural = "Правила бюджета"
        constraints = [models.UniqueConstraint(fields=["version", "department", "account"],
                                               name="pl_budgetline_uniq")]


class BudgetCell(models.Model):
    """Ручная сумма в ячейке — главнее правила."""

    version = models.ForeignKey(BudgetVersion, on_delete=models.CASCADE, related_name="cells")
    department = models.ForeignKey("pl.Department", on_delete=models.CASCADE, related_name="+")
    account = models.ForeignKey(GLAccount, on_delete=models.CASCADE, related_name="+")
    month = models.PositiveSmallIntegerField()
    amount = models.DecimalField(max_digits=16, decimal_places=2)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["version", "department", "account", "month"],
                                               name="pl_budgetcell_uniq")]


class BudgetValue(models.Model):
    """Рассчитанный бюджет — та же форма, что строка витрины P&L (для отчёта и план-факта)."""

    version = models.ForeignKey(BudgetVersion, on_delete=models.CASCADE, related_name="values")
    period = models.DateField(db_index=True)
    year = models.IntegerField(db_index=True)
    month = models.IntegerField()
    department = models.CharField(max_length=100, db_index=True)
    section = models.IntegerField()
    account_code = models.CharField(max_length=7, db_index=True)
    account_name = models.CharField(max_length=200)
    group_code = models.CharField(max_length=7)
    group_name = models.CharField(max_length=200)
    source = models.CharField(max_length=10)                 # PLAN / ALLOC
    amount = models.FloatField()
    is_manual = models.BooleanField(default=False)
    calc_amount = models.FloatField(null=True, blank=True)     # по правилу — для ручных
    is_estimate = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=["version", "year"])]


class CashTerm(models.Model):
    """Как статья P&L превращается в деньги: сдвиг оплаты и НДС."""

    account = models.OneToOneField(GLAccount, on_delete=models.CASCADE, related_name="+",
                                   verbose_name="Счёт P&L или группа")
    lag = models.SmallIntegerField(default=0, verbose_name="Сдвиг оплаты, мес.",
                                   help_text="0 — в том же месяце, −1 — авансом за месяц до, 1 — в следующем месяце")
    with_vat = models.BooleanField(default=True, verbose_name="Платится с НДС")
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Комментарий")

    class Meta:
        verbose_name = "Условие оплаты (бюджет денег)"
        verbose_name_plural = "Условия оплат (бюджет денег)"
        ordering = ["account__code"]

    def __str__(self) -> str:
        return str(self.account)


class CashBudgetLine(models.Model):
    """Строка бюджета денег вне P&L: налоги, кредиты, вложения, дивиденды."""

    version = models.ForeignKey(BudgetVersion, on_delete=models.CASCADE, related_name="cash_lines",
                                verbose_name="Бюджет")
    cf_item = models.ForeignKey(CFItem, on_delete=models.PROTECT, related_name="+", verbose_name="Статья ДДС")
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Комментарий")
    m1 = models.DecimalField("янв", max_digits=16, decimal_places=2, default=0)
    m2 = models.DecimalField("фев", max_digits=16, decimal_places=2, default=0)
    m3 = models.DecimalField("мар", max_digits=16, decimal_places=2, default=0)
    m4 = models.DecimalField("апр", max_digits=16, decimal_places=2, default=0)
    m5 = models.DecimalField("май", max_digits=16, decimal_places=2, default=0)
    m6 = models.DecimalField("июн", max_digits=16, decimal_places=2, default=0)
    m7 = models.DecimalField("июл", max_digits=16, decimal_places=2, default=0)
    m8 = models.DecimalField("авг", max_digits=16, decimal_places=2, default=0)
    m9 = models.DecimalField("сен", max_digits=16, decimal_places=2, default=0)
    m10 = models.DecimalField("окт", max_digits=16, decimal_places=2, default=0)
    m11 = models.DecimalField("ноя", max_digits=16, decimal_places=2, default=0)
    m12 = models.DecimalField("дек", max_digits=16, decimal_places=2, default=0)

    class Meta:
        verbose_name = "Строка бюджета денег вне P&L"
        verbose_name_plural = "Бюджет денег: строки вне P&L"
        ordering = ["cf_item__code"]

    def months(self) -> list[float]:
        return [float(getattr(self, f"m{i}")) for i in range(1, 13)]


class CampaignChannel(models.TextChoices):
    ONLINE = "ONLINE", "Онлайн-реклама"
    SOCIAL = "SOCIAL", "Соцсети и блогеры"
    OUTDOOR = "OUTDOOR", "Наружная и в ТЦ"
    EVENT = "EVENT", "Мероприятия"
    PROMO = "PROMO", "Акции и скидки"
    CRM = "CRM", "Рассылки и CRM"
    PRINT = "PRINT", "Полиграфия и POS"
    OTHER = "OTHER", "Прочее"


class CampaignStatus(models.TextChoices):
    PLAN = "PLAN", "Запланирована"
    ACTIVE = "ACTIVE", "Идёт"
    DONE = "DONE", "Завершена"
    CANCEL = "CANCEL", "Отменена"


class MarketingCampaign(models.Model):
    name = models.CharField(max_length=200, verbose_name="Кампания")
    channel = models.CharField(max_length=10, choices=CampaignChannel.choices, default=CampaignChannel.ONLINE,
                               verbose_name="Канал (устар.)")
    cf_item = models.ForeignKey(CFItem, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
                                verbose_name="Канал — статья ДДС",
                                help_text="Подстатья маркетинга. Счёт P&L берётся из «Привязки статей ДДС»")
    department = models.ForeignKey("pl.Department", on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+", verbose_name="Подразделение",
                                   help_text="Пусто — на всю компанию («Общие расходы»)")
    date_from = models.DateField(verbose_name="С")
    date_to = models.DateField(verbose_name="По")
    budget = models.DecimalField(max_digits=14, decimal_places=2, verbose_name="Бюджет, ₽ без НДС")
    account = models.ForeignKey(GLAccount, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                verbose_name="Счёт P&L", help_text="Ставится сам по статье ДДС")
    uplift = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True,
                                 verbose_name="Ожидаемый рост выручки, %",
                                 help_text="На время кампании; попадает в бюджет выручки")
    status = models.CharField(max_length=10, choices=CampaignStatus.choices, default=CampaignStatus.PLAN,
                              verbose_name="Статус")
    cp_inns = models.CharField(max_length=300, blank=True, default="", verbose_name="ИНН подрядчиков",
                               help_text="Через запятую — для факта затрат по кампании")
    goal = models.CharField(max_length=300, blank=True, default="", verbose_name="Цель / механика")

    class Meta:
        verbose_name = "Маркетинговая кампания"
        verbose_name_plural = "Календарь маркетинга"
        ordering = ["date_from", "name"]

    def __str__(self) -> str:
        return self.name

    def days(self) -> int:
        return (self.date_to - self.date_from).days + 1


class CashBudgetCell(models.Model):
    """Ручная сумма бюджета денег: подразделение × статья ДДС × месяц (заменяет расчёт из P&L).
    Без подразделения — правка итога компании."""

    version = models.ForeignKey(BudgetVersion, on_delete=models.CASCADE, related_name="cash_cells")
    department = models.ForeignKey("pl.Department", on_delete=models.CASCADE, related_name="+", null=True,
                                   blank=True, verbose_name="Подразделение")
    cf_item = models.ForeignKey(CFItem, on_delete=models.CASCADE, related_name="+", verbose_name="Статья ДДС")
    month = models.PositiveSmallIntegerField()
    amount = models.DecimalField(max_digits=16, decimal_places=2)
    note = models.CharField(max_length=300, blank=True, default="", verbose_name="Комментарий")

    class Meta:
        verbose_name = "Ручная сумма бюджета денег"
        verbose_name_plural = "Ручные суммы бюджета денег"
        unique_together = [("version", "department", "cf_item", "month")]


class BudgetEdit(models.Model):
    """Журнал правок бюджета: ячейки P&L и денег, правила, сбросы — с возможностью вернуть."""

    KINDS = [("CELL", "Ячейка P&L"), ("CASH", "Ячейка денег"), ("RULE", "Правило"), ("RESET", "Сброс ручных")]

    version = models.ForeignKey(BudgetVersion, on_delete=models.CASCADE, related_name="edits")
    kind = models.CharField(max_length=5, choices=KINDS)
    department = models.CharField(max_length=100, blank=True, default="")
    code = models.CharField(max_length=10, blank=True, default="")
    label = models.CharField(max_length=300, blank=True, default="")
    month = models.PositiveSmallIntegerField(null=True, blank=True)
    old = models.JSONField(null=True, blank=True)
    new = models.JSONField(null=True, blank=True)
    user = models.CharField(max_length=150, blank=True, default="")
    at = models.DateTimeField(auto_now_add=True)
    reverted = models.BooleanField(default=False)

    class Meta:
        verbose_name = "Правка бюджета"
        verbose_name_plural = "История правок бюджета"
        ordering = ["-at", "-id"]
